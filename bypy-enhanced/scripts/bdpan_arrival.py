"""Shared validation for direct XPAN share reception. No network operations."""
import contextlib
import io
import re
import unicodedata


class ArrivalError(RuntimeError):
    """Only fixed codes, never paths, signed URLs, tokens or remote messages."""
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _require(ok, code):
    if not ok:
        raise ArrivalError(code)


def _external(code, fn, *args):
    try:
        # Legacy callbacks sometimes print details and raise SystemExit.
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return fn(*args)
    except (Exception, SystemExit):
        raise ArrivalError(code) from None


def _key(text):
    return unicodedata.normalize("NFKC", text).casefold().rstrip(" .")


def _component(name):
    for text in (name, unicodedata.normalize("NFKC", name)):
        _require(text not in ("", ".", "..", "~") and text == text.strip()
                 and not text.endswith(".") and not re.search(
                     r'[/\\\x00-\x1f\x7f-\x9f\ud800-\udfff]|%[0-9a-fA-F]{2}', text)
                 and not any(unicodedata.category(c) == "Cf" for c in text), "invalid_name")


def _id(value):
    _require(isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,31}", value), "invalid_identity")


def _manifest(expected):
    _require(isinstance(expected, dict) and expected, "invalid_manifest")
    names = set()
    for relative, length in expected.items():
        _require(isinstance(relative, str) and (length is None or
                 (type(length) is int and length >= 0)), "invalid_manifest")
        parts = relative.split("/")
        for part in parts:
            _component(part)
        if len(parts) > 1:
            parent = relative.rpartition("/")[0]
            _require(parent in expected and expected[parent] is None, "invalid_manifest")
        key = tuple(map(_key, parts))
        _require(key not in names, "ambiguous_manifest")
        names.add(key)
