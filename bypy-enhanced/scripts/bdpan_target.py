"""Read-only checks of an existing destination for a direct share transfer.

A matching tree alone cannot identify who wrote it. The caller must also
validate the transfer receipt and bind the result to the planned account.
"""
import re
import unicodedata

from bdpan_arrival import _component, _external, _id, _key, _manifest, _require
from bdpan_forest import _entry


class Problem(Exception):
    """Only fixed operation names and sanitized numeric provider codes."""
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def need(condition, code):
    if not condition:
        raise Problem(code)


def validate_destination(target):
    """Validate without rewriting, prefixing or URL-decoding the requested path."""
    _require(isinstance(target, str) and target.startswith("/"), "invalid_target")
    if target == "/":
        return target
    parts = target[1:].split("/")
    for part in parts:
        _component(part)
        _require(not re.search(r'[:*?"<>|]', unicodedata.normalize("NFKC", part)),
                 "invalid_target")
    return target


def _selection(target, expected):
    validate_destination(target)
    _manifest(expected)
    tops = {}
    for relative in expected:
        # Explicit destinations are never rewritten or used as staging areas.
        validate_destination(target.rstrip("/") + "/" + relative)
        if "/" not in relative:
            tops[_key(relative)] = relative
    return tops


class Target:
    def __init__(self, list_files):
        self.list_files = list_files

    def _rows(self, parent):
        def read():
            try:
                rows = self.list_files(parent)
            except Problem as exc:
                return exc
            if not isinstance(rows, (list, tuple)):
                raise ValueError
            return [_entry(parent, row) for row in rows]
        rows = _external("listing_unavailable", read)
        if isinstance(rows, Problem):
            raise rows
        _require(len({fid for fid, row in rows}) == len(rows) and
                 len({row["path"] for fid, row in rows}) == len(rows), "ambiguous_listing")
        return rows

    def _identity(self, target):
        if target == "/":
            return "/"
        parent, _, name = target.rpartition("/")
        hits = [(fid, row) for fid, row in self._rows(parent or "/")
                if _key(row["server_filename"]) == _key(name)]
        _require(len(hits) == 1 and hits[0][1]["path"] == target and hits[0][1]["isdir"],
                 "directory_identity_unavailable")
        identity = str(hits[0][0])
        _id(identity)
        return identity

    def available(self, target):
        """Read without exposing account details or unrelated file names."""
        validate_destination(target)
        identity = self._identity(target)
        count = len(self._rows(target))
        _require(self._identity(target) == identity, "directory_changed")
        return count

    def probe(self, target, expected):
        """Check all selected top names before submission, including aliases."""
        tops = _selection(target, expected)
        identity = self._identity(target)
        for _, row in self._rows(target):
            _require(_key(row["server_filename"]) not in tops, "destination_occupied")
        _require(self._identity(target) == identity, "directory_changed")
        return identity

    def inspect(self, target, expected, destination_id):
        """Return selected metadata or None for incomplete listings. Never move data."""
        tops = _selection(target, expected)
        _require(self._identity(target) == destination_id, "directory_changed")
        prefix = target.rstrip("/") + "/"
        snapshot = {}
        identities = {destination_id}
        pending = [target]
        while pending:
            parent = pending.pop()
            for number, row in self._rows(parent):
                name = row["server_filename"]
                if parent == target:
                    top = tops.get(_key(name))
                    if top is None:
                        continue
                    _require(name == top, "ambiguous_destination")
                relative = row["path"][len(prefix):]
                _require(relative in expected, "unexpected_entry")
                size = None if row["isdir"] else row["size"]
                _require(expected[relative] == size, "type_or_size_changed")
                fid = str(number)
                _id(fid)
                _require(fid not in identities, "repeated_identity")
                identities.add(fid)
                snapshot[relative] = [fid, size]
                if size is None:
                    pending.append(row["path"])
        if len(snapshot) == len(expected):
            # Recheck top-level identities after descending by path. Include
            # neither unrelated siblings nor any new ambiguous equivalents.
            final = {}
            for number, row in self._rows(target):
                name = row["server_filename"]
                if _key(name) in tops:
                    final[name] = [str(number), None if row["isdir"] else row["size"]]
            _require(final == {name:snapshot[name] for name in tops.values()}, "top_changed")
        _require(self._identity(target) == destination_id, "directory_changed")
        return snapshot if len(snapshot) == len(expected) else None
