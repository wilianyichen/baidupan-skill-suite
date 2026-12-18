"""Per-operation state protection. Keep keys out of the repository and journal.

Windows retains the original DPAPI blobs. Linux requires a user-provisioned
key, and binds the sealed state to the purpose, uid and absolute journal path.
"""
import base64
import os
from pathlib import Path
import stat
import sys

KEY_ENV = "BDPAN_STATE_KEY_FILE"
_HEADER = b"bdpan-aesgcm-v1\0"


class StateError(Exception):
    """Only stable codes. Never echo a key path, input bytes or a backend error."""


def backend():
    if os.name == "nt":
        return "windows-dpapi"
    if sys.platform == "linux":
        return "linux-aesgcm"
    return "unsupported"


def _linux_key(excluded):
    configured = os.environ.get(KEY_ENV)
    if not configured:
        raise StateError("key_not_configured")
    path = Path(configured)
    unsafe = "key_file_unsafe"
    if (not path.is_absolute() or str(path) != configured or path.anchor != "/"
            or ".." in path.parts or not path.name or path in excluded
            or Path(__file__).resolve().parents[2] in path.parents):
        raise StateError(unsafe)

    # Walk by descriptor. O_NOFOLLOW on only the last component would still
    # allow a symlink in a parent directory to redirect the key lookup.
    flags = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open("/", flags)
    try:
        for component in path.parts[1:-1]:
            child = os.open(component, flags, dir_fd=directory)
            os.close(directory)
            directory = child
            try:
                os.stat(".git", dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise StateError(unsafe)
        parent = os.fstat(directory)
        if parent.st_uid != os.geteuid() or stat.S_IMODE(parent.st_mode) != 0o700:
            raise StateError(unsafe)
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    finally:
        os.close(directory)
    try:
        meta = os.fstat(fd)
        if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.geteuid()
                or meta.st_nlink != 1 or stat.S_IMODE(meta.st_mode) not in (0o400, 0o600)):
            raise StateError(unsafe)
        if meta.st_size != 32:
            raise StateError("key_size_invalid")
        data = os.read(fd, 33)
        if len(data) != 32:
            raise StateError("key_size_invalid")
        return data
    finally:
        os.close(fd)


class StateProtector:
    """Pin one backend and key per job, including all of its checkpoints."""

    def __init__(self, label, path, *excluded):
        self.label = label
        self.backend = backend()
        if self.backend == "unsupported":
            raise StateError("unsupported_platform")
        try:
            if self.backend == "windows-dpapi":
                import win32crypt
                self.dpapi = win32crypt
            else:
                from cryptography.hazmat.primitives.ciphers.aead import AESGCM
                try:
                    key = _linux_key((path, *excluded))
                except (OSError, ValueError):
                    raise StateError("key_file_unsafe") from None
                self.cipher = AESGCM(key)
                self.aad = (_HEADER + label.encode("ascii") + b"\0"
                            + str(os.geteuid()).encode("ascii") + b"\0" + os.fsencode(path))
            # Verify both directions before a lock, network request or cloud write.
            if self.open(self.seal(b"probe")) != b"probe":
                raise StateError("backend_unavailable")
        except StateError as exc:
            if str(exc) == "state_authentication_failed":
                raise StateError("backend_unavailable") from None
            raise
        except Exception:
            raise StateError("backend_unavailable") from None

    def seal(self, data):
        try:
            if self.backend == "windows-dpapi":
                blob = self.dpapi.CryptProtectData(data, self.label, None, None, None, 1)
            else:
                nonce = os.urandom(12)
                blob = _HEADER + nonce + self.cipher.encrypt(nonce, data, self.aad)
            return base64.b64encode(blob).decode("ascii")
        except Exception:
            raise StateError("backend_unavailable") from None

    def open(self, encoded):
        try:
            blob = base64.b64decode(encoded, validate=True)
            if self.backend == "windows-dpapi":
                label, raw = self.dpapi.CryptUnprotectData(blob, None, None, None, 1)
                if label != self.label:
                    raise ValueError
                return raw
            if not blob.startswith(_HEADER):
                raise ValueError
            body = blob[len(_HEADER):]
            return self.cipher.decrypt(body[:12], body[12:], self.aad)
        except Exception:
            raise StateError("state_authentication_failed") from None


def sync_parent(path):
    """Make journal creation/replacement durable before a one-way transition."""
    if sys.platform == "linux":
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
