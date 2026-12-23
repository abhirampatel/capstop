"""H8 dashboard token file."""

import os
import secrets
import stat
import sys


def token_path(db: str | None, explicit: str | None) -> str:
    if explicit:
        return explicit
    if db:
        return os.path.join(os.path.dirname(os.path.abspath(db)) or ".", "capstop.token")
    root = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(root, "capstop", "capstop.token")


def _reason(path: str) -> str | None:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(st.st_mode):
        return "symlink"
    if not stat.S_ISREG(st.st_mode):
        return "not a regular file"
    if st.st_uid != os.getuid():
        return "wrong owner"
    if st.st_mode & 0o077:
        return f"mode {stat.S_IMODE(st.st_mode):o}, need 0600"
    parent = os.path.dirname(os.path.abspath(path)) or "."
    pst = os.lstat(parent)
    if (pst.st_mode & 0o002) and not (pst.st_mode & stat.S_ISVTX):
        return "unsafe directory"
    return None


def _fail(path: str, reason: str) -> None:
    print(f"capstop: error: unsafe token file {path}: {reason}", file=sys.stderr)
    raise SystemExit(2)


def _create(path: str, token: str) -> None:
    d = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(d, mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, token.encode())
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        try:
            os.unlink(path)
        except OSError:
            pass
        raise
    os.close(fd)


def _replace(path: str, token: str) -> None:
    d = os.path.dirname(os.path.abspath(path)) or "."
    tmp = os.path.join(d, ".capstop.token.tmp")
    try:
        os.unlink(tmp)
    except FileNotFoundError:
        pass
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, token.encode())
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)
    os.chmod(path, 0o600)


def load_or_create(path: str, rotate: bool = False, show: bool = True) -> str:
    exists = os.path.lexists(path)
    if exists:
        reason = _reason(path)
        if reason:
            _fail(path, reason)
        if not rotate:
            with open(path) as f:
                token = f.read().strip()
            if not token:
                _fail(path, "not a regular file")
            return token
    token = secrets.token_hex(32)
    if exists and rotate:
        _replace(path, token)
    else:
        _create(path, token)
    if show:
        print(f"capstop: token {token}", file=sys.stderr)
    else:  # container/public mode: logs are shipped, so name the file only
        print(f"capstop: token created in {path} (not printed; read that file)", file=sys.stderr)
    return token
