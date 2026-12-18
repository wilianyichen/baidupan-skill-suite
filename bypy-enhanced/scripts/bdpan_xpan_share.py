"""Direct link reception via the user's existing XPAN OAuth grant.

The requested directory is the path field on the sole transfer request.
Never follow redirects, create a staging folder, move a result, or retry a write.
"""
import json
import re
from urllib.parse import unquote

import requests

from bdpan_arrival import _component
from bdpan_discover import clean_row, cloud, unique
from bdpan_target import Problem, need, validate_destination

BASE = "https://pan.baidu.com/rest/2.0/xpan/"
ROUTES = {
    "list": ("GET", "share"), "verify": ("POST", "share"),
    "transfer": ("POST", "share"), "uinfo": ("GET", "nas"),
    "directory": ("GET", "file"),
}
ERRORS = {
    20013: "app_permission", 20020: "path_scope", 31024: "access_denied",
    -6: "authentication", 20016: "token_expired", 20017: "token_invalid",
    31045: "token_rejected", -7: "name_or_permission", -8: "exists",
    -9: "missing", -10: "quota", 2: "parameter", 10: "exists", 12: "batch_error",
    111: "busy", 255: "selection_limit", 2131: "missing_share", 20012: "rate_limit",
    31034: "rate_limit", 31064: "upload_path", 20022: "path_format",
}
SHORT = r"[A-Za-z0-9_-]{1,128}"
PWD = r"[A-Za-z0-9]{4}"


def parse_link(text, password=""):
    """Parse locally. Never fetch the pasted URL or pass it to a subprocess."""
    for pattern in (rf"/s/[15]({SHORT})(?:\?pwd=({PWD}))?", rf"/share/init\?surl=({SHORT})(?:&pwd=({PWD}))?"):
        match = re.fullmatch("https://pan[.]baidu[.]com" + pattern, text)
        if match:
            key, attached = match.groups()
            need(not (attached and password), "two_passwords")
            need(not password or re.fullmatch(PWD, password), "invalid_password")
            return key, attached or password
    raise Problem("invalid_share_link")


def decimal(value):
    need(re.fullmatch(r"[1-9][0-9]{0,19}", str(value)), "invalid_identity")
    return str(value)


def _more(data, count, page_size):
    flags = {str(data[key]) for key in ("has_more", "hasmore") if key in data}
    if not flags:
        return count >= page_size
    need(len(flags) == 1 and flags <= {"0", "1"}, "pagination_unknown")
    more = "1" in flags
    need(count or not more, "pagination_stalled")
    return more


def check_row_status(row):
    """Absent per-entry statuses are normal. Any explicit error invalidates the list."""
    need(isinstance(row, dict) and all(str(row.get(key, 0)) == "0"
                                      for key in ("errno", "error_code")), "directory_row_error")


def _response(response, operation):
    status = response.status_code
    need(200 <= status < 300, f"{operation}_http_{status}")
    need(len(response.content) <= 16*1024*1024, operation+"_oversized")
    try:
        data = response.json()
    except ValueError:
        raise Problem(operation+"_invalid_response") from None
    need(isinstance(data, dict), operation+"_invalid_response")
    codes = {str(data[key]) for key in ("errno", "error_code") if key in data}
    need(len(codes) == 1, operation+"_unknown_status")
    code = codes.pop()
    need(re.fullmatch(r"0|-?[1-9][0-9]{0,8}", code), operation+"_unknown_status")
    if int(code):
        if operation=="list" and int(code) in (-9,-21):
            label = "extraction_required_or_invalid" if int(code)==-9 else "cancelled"
            raise Problem(f"{operation}_{label}_{int(code)}")
        raise Problem(f"{operation}_{ERRORS.get(int(code),'api')}_{int(code)}")
    return data


class Client:
    def __init__(self, token, shorturl="", password=""):
        need(isinstance(token, str) and token.strip(), "authorization_required")
        need(not shorturl or re.fullmatch(SHORT, shorturl), "invalid_share_link")
        need(not password or shorturl and re.fullmatch(PWD, password), "invalid_password")
        self._token = token
        self._password = password
        self.shorturl = shorturl
        self._key = ""
        self._verified = False
        self.share_id = self.owner = None
        self._cache = {}
        self._folders = {"": "/"}
        self._listed = set()

    def _request(self, operation, query=None, form=None):
        verb, resource = ROUTES[operation]
        params = dict(query or {})
        params.update(access_token=self._token, method="list" if operation=="directory" else operation)
        try:
            with requests.Session() as session:
                session.trust_env = False
                headers={"User-Agent":"pan.baidu.com"}
                if resource=="share" and verb=="POST":
                    # XPAN verify/transfer both reject this client with errno=2
                    # without the service Referer. It is never a user share URL.
                    headers["Referer"]="pan.baidu.com"
                with session.request(verb, BASE+resource, params=params, data=form,
                                     headers=headers,
                                     timeout=(8, 45), allow_redirects=False) as response:
                    return _response(response, operation)
        except requests.exceptions.SSLError:
            raise Problem(operation+"_tls") from None
        except requests.RequestException:
            raise Problem(operation+"_transport") from None

    def identity(self):
        return decimal(self._request("uinfo").get("uk"))

    def list_files(self, directory, *, max_entries=None):
        """Use one grant. At most one extra row is needed to detect budget overflow."""
        cloud(directory, root=True)
        need(max_entries is None or (type(max_entries) is int and max_entries >= 0),
             "inventory_budget")
        found, seen = [], set()
        for _ in range(500):
            limit = 1000 if max_entries is None else min(1000, max_entries - len(found) + 1)
            data = self._request("directory", dict(dir=directory, start=len(found), limit=limit, web=1))
            rows = data.get("list")
            need(isinstance(rows, list), "directory_incomplete")
            need(max_entries is None or len(found) + len(rows) <= max_entries, "inventory_budget")
            need(len(rows) <= limit, "directory_incomplete")
            for r in rows:
                check_row_status(r)
                path = r.get("path")
                need(isinstance(path,str) and path not in seen, "directory_ambiguous")
                seen.add(path)
            found.extend(rows)
            if not _more(data, len(rows), limit):
                return found
            if max_entries is not None and len(found) == max_entries:
                # A full page without flags needs an extra one-row probe. A
                # positive flag already proves the remaining budget is insufficient.
                need("has_more" not in data and "hasmore" not in data, "inventory_budget")
        raise Problem("directory_page_limit")

    def _verify(self):
        need(self.shorturl, "missing_link")
        if self._password and not self._verified:
            data = self._request("verify", {"surl":self.shorturl}, {"pwd":self._password})
            raw = data.get("randsk")
            need(isinstance(raw,str) and 0<len(raw)<=4096, "verify_no_key")
            self._key = unquote(raw, errors="strict")
            self._password = ""
        self._verified = True

    def entries(self, source=""):
        source = "" if source == "/" else source
        if source:
            cloud(source)
        if source in self._cache:
            return self._cache[source]
        self._verify()
        if source not in self._folders:
            parent = ""
            for part in source[1:].split("/"):
                self.entries(parent)
                parent += "/"+part
                need(parent in self._folders, "source_directory_missing")
        directory = self._folders[source]
        found, seen = [], set()
        for page in range(1,501):
            query = dict(page=page, num=100, web=1, sekey=self._key)
            if source:
                # fid without dir can silently return the top level again.
                query.update(shareid=self.share_id, uk=self.owner, dir=directory, showempty=1)
            else:
                query.update(shorturl=self.shorturl, root=1)
            data = self._request("list", query)
            current = (decimal(data.get("share_id", data.get("shareid", self.share_id))),
                       decimal(data.get("uk", self.owner)))
            if not self.share_id:
                self.share_id, self.owner = current
            need(current == (self.share_id, self.owner), "different_share")
            rows = data.get("list")
            need(isinstance(rows, list) and len(rows)<=100, "list_incomplete")
            for item in rows:
                need(isinstance(item,dict), "invalid_entry")
                check_row_status(item)
                path = item.get("path") or ""
                need(isinstance(path,str), "invalid_entry")
                name = item.get("server_filename") or item.get("filename") or path.rpartition("/")[2]
                need(isinstance(name,str) and (not path or name==path.rpartition("/")[2]), "invalid_entry")
                _component(name)
                # XPAN may return a path in the sender's drive. Expose only the link-relative path.
                row = clean_row(dict(item, path=source+"/"+name))
                need(row["fs_id"] not in seen, "duplicate_or_repeated_page")
                seen.add(row["fs_id"])
                if source:
                    need(path == directory.rstrip("/")+"/"+name, "wrong_source_directory")
                if row["isdir"]:
                    if path:
                        cloud(path)
                    self._folders[row["path"]] = path or row["path"]
                found.append(row)
            if not _more(data, len(rows), 100):
                break
        else:
            raise Problem("list_page_limit")
        unique(found)
        for row in found:
            self._listed.add(row["fs_id"])
        self._cache[source] = found
        return found

    def submit(self, target, keys):
        validate_destination(target)
        need(self.owner and self.share_id and isinstance(keys,list) and keys, "empty_selection")
        need(len(keys)==len(set(keys)) and set(keys)<=self._listed, "unlisted_selection")
        ids = [int(decimal(value)) for value in keys]
        query = {"from":self.owner, "shareid":self.share_id, "sekey":self._key}
        form = {"path":target, "fsidlist":json.dumps(ids,separators=(",",":")), "async":"0"}
        return self._request("transfer", query, form)
