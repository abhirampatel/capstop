"""Offline license keys (SPEC-slice3 S5): `capstop1.<b64url payload>.<b64url Ed25519 sig>`.

Public keys are a constant kid -> key map. There is no env, file or CLI override.
Licensing never touches spend enforcement: the proxy, reserve/settle and 402 paths never call this.
"""

import base64
import binascii
import json
import os
import re
import sqlite3
import stat
import time
from datetime import UTC, datetime
from pathlib import Path

from . import ed25519

# Release kids. The private half never lives in this repo or an image.
# "release-1" is Abhiram's (vendor) release public key; its private half is held offline by him.
RELEASE_PUBLIC_KEYS = {
    "release-1": "750f1207f91cd6d285006de720790c7f667e25fd1a085280916be0bff6beb875",
}
# G1: added only in the test image (`--build-arg CAPSTOP_TEST_IMAGE=1` writes capstop/_test_image.py).
# TEST key public half, never a production key. Its private half is not in this repo; tests
# patch in an ephemeral keypair generated at runtime (tests/license_fixture.py).
_TEST_IMAGE_KIDS = {"test-1": "b9832a4342f80ee180f597d06c4f5c6795d48c047e85943b8e7fa7549e7173c4"}

FEATURES = ("multi_instance", "team_budgets", "signed_webhooks", "client_budgets", "rebill_export")
PLANS = ("pro", "team", "agency")
SKEW_S = 300
EXPIRING_S = 14 * 86400
MAX_TOKEN_BYTES = 16 * 1024
_B64U = re.compile(r"^[A-Za-z0-9_-]+$")


def kids() -> dict:
    """The ONLY source of accepted license verification keys (a fresh copy of the map).

    Release builds: RELEASE_PUBLIC_KEYS only. The test kids are added only when the test-image
    marker capstop/_test_image.py exists. Every caller (license check, CLI, billing signing-key
    check) must use this function and never merge the kid maps itself.
    """
    keys = dict(RELEASE_PUBLIC_KEYS)
    if _test_image():
        keys.update(_TEST_IMAGE_KIDS)
    return keys


def _test_image() -> bool:
    """True only if the marker is a real file inside THIS installed capstop package directory.

    Deliberately not importlib/find_spec/__path__: those search every __path__ entry, which a
    sitecustomize on PYTHONPATH can extend at runtime. Symlinks are resolved and must stay inside
    the package dir.
    """
    pkg = Path(__file__).resolve().parent
    try:
        marker = (pkg / "_test_image.py").resolve(strict=True)
    except OSError:
        return False
    return marker.is_file() and marker.parent == pkg


class Result:
    __slots__ = ("claims", "reason", "status")

    def __init__(self, status: str, reason: str | None, claims: dict | None = None):
        self.status, self.reason, self.claims = status, reason, claims

    @property
    def active(self) -> bool:
        return self.status in ("valid", "expiring")


def _b64u(s: str) -> bytes:
    if not _B64U.fullmatch(s):
        raise ValueError("not base64url")
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _ts(v) -> float:
    if not isinstance(v, str) or not v.endswith("Z"):
        raise ValueError("timestamp")
    return datetime.fromisoformat(v).replace(tzinfo=UTC).timestamp()


def _parse(token: str):
    if not isinstance(token, str) or len(token) > MAX_TOKEN_BYTES:
        raise ValueError
    parts = token.strip().split(".")
    if len(parts) != 3 or parts[0] != "capstop1":
        raise ValueError
    try:
        payload, sig = _b64u(parts[1]), _b64u(parts[2])
    except (ValueError, binascii.Error):
        raise ValueError from None
    claims = json.loads(payload)
    if not isinstance(claims, dict) or "alg" in claims:
        raise ValueError
    return payload, sig, claims


def verify(token: str | None, now: float, last_seen: float | None = None) -> Result:
    """The verifier the running process uses (embedded kids only)."""
    return check_token(token, now, last_seen)


def check_token(
    token: str | None, now: float, last_seen: float | None = None, keys: dict | None = None
) -> Result:
    """Verify a key at `now`. `last_seen` is the persisted license_clock (rollback guard)."""
    if not token:
        return Result("none", "not_installed")
    try:
        payload, sig, claims = _parse(token)
    except (ValueError, UnicodeDecodeError):
        return Result("invalid", "malformed")
    if len(sig) != 64 or not isinstance(claims.get("kid"), str):
        return Result("invalid", "malformed")
    keyring = kids() if keys is None else keys
    pub = keyring.get(claims["kid"])
    if pub is None:
        return Result("invalid", "unknown_kid", claims)
    if not ed25519.verify(bytes.fromhex(pub), payload, sig):
        return Result("invalid", "bad_signature")
    if claims.get("v") != 1 or isinstance(claims.get("v"), bool):
        return Result("invalid", "bad_version", claims)
    if claims.get("aud") != "capstop":
        return Result("invalid", "wrong_aud", claims)
    mi = claims.get("max_instances")
    try:
        issued, expires = _ts(claims.get("issued_at")), _ts(claims.get("expires_at"))
        ok = (
            claims.get("plan") in PLANS
            and isinstance(claims.get("features"), list)
            and type(mi) is int
            and 1 <= mi <= 1024
        )
    except ValueError:
        ok = False
    if not ok:
        return Result("invalid", "malformed", claims)
    if issued > now + SKEW_S:
        return Result("invalid", "future_issued_at", claims)
    if last_seen is not None and now < last_seen - SKEW_S:
        return Result("invalid", "clock", claims)
    if now >= expires:
        return Result("expired", "expired", claims)
    if expires - now <= EXPIRING_S:
        return Result("expiring", None, claims)
    return Result("valid", None, claims)


def features_of(claims: dict | None) -> list:
    raw = (claims or {}).get("features")
    return [f for f in FEATURES if isinstance(raw, list) and f in raw]


def _utc_date(ts: float):
    return datetime.fromtimestamp(ts, tz=UTC).date()


def describe(res: Result, now: float, source: str | None, instances_in_use: int = 1) -> dict:
    """The `License` API shape. Never includes the key, signature, sub or lic_id."""
    c = (
        res.claims
        if res.status not in ("none",) and res.reason not in ("malformed", "bad_signature")
        else None
    )
    expires_at = c.get("expires_at") if c and isinstance(c.get("expires_at"), str) else None
    days = None
    if expires_at and res.status in ("valid", "expiring", "expired"):
        try:
            # calendar days between UTC dates, so the count does not drop a day seconds after midnight (check 47)
            days = (_utc_date(_ts(expires_at)) - _utc_date(now)).days
        except ValueError:
            days = None
    return {
        "status": res.status,
        "reason": res.reason,
        "plan": c["plan"] if res.active else "free",
        "features": features_of(c),
        "kid": c.get("kid") if c and isinstance(c.get("kid"), str) else None,
        "expires_at": expires_at,
        "days_left": days,
        "max_instances": c["max_instances"] if res.active else 1,
        "instances_in_use": instances_in_use,
        "source": source,
    }


class UnsafeFile(Exception):
    pass


def _check_file(path: str) -> None:
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
        raise UnsafeFile(path)


def read_file(path: str) -> str | None:
    try:
        _check_file(path)
        with open(path) as f:
            return f.read(MAX_TOKEN_BYTES + 1).strip() or None
    except FileNotFoundError:
        return None


def write_file(path: str, token: str) -> None:
    """Atomic 0600 write (temp file in the same dir + os.replace), v2 unsafe-file rules."""
    if os.path.lexists(path):
        _check_file(path)
    d = os.path.dirname(os.path.abspath(path)) or "."
    tmp = os.path.join(d, f".capstop.license.{os.getpid()}.tmp")
    old = os.umask(0o077)
    try:
        if os.path.lexists(tmp):
            os.unlink(tmp)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, token.encode())
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    finally:
        os.umask(old)


class ClockFile:
    """license_clock: the max observed UTC, a 0600 file next to the SQLite db."""

    def __init__(self, path: str):
        self.path = path

    def read(self) -> tuple[str, float | None]:
        """-> ("missing", None) | ("bad", None) for an unsafe/unparsable file | ("ok", value)."""
        if not os.path.lexists(self.path):
            return "missing", None
        try:
            _check_file(self.path)
            with open(self.path) as f:
                return "ok", float(f.read().strip())
        except (OSError, ValueError, UnsafeFile):
            return "bad", None

    def get(self) -> float | None:
        return self.read()[1]

    def advance(self, now: float) -> None:
        cur = self.get()
        if cur is not None and cur >= now:
            return
        try:
            write_file(self.path, repr(now))
        except (OSError, UnsafeFile):
            pass


class SqliteClock:
    """L4: the same max-seen time kept in the ledger db (settings table), so deleting or chmod-ing the
    license_clock file cannot reset the rollback guard."""

    KEY = "license_clock"

    def __init__(self, db_path: str):
        self.db_path = db_path

    def _conn(self):
        return sqlite3.connect(self.db_path, timeout=5)

    def get(self) -> float | None:
        if not os.path.exists(self.db_path):  # never create the db from here
            return None
        try:
            c = self._conn()
            try:
                r = c.execute("SELECT value FROM settings WHERE key = ?", (self.KEY,)).fetchone()
            finally:
                c.close()
            return float(r[0]) if r else None
        except (sqlite3.Error, ValueError, TypeError):
            return None

    def advance(self, now: float) -> None:
        cur = self.get()
        if (cur is not None and cur >= now) or not os.path.exists(self.db_path):
            return
        try:
            c = self._conn()
            try:
                c.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")
                c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (self.KEY, repr(now)))
                c.commit()
            finally:
                c.close()
        except sqlite3.Error:
            pass


class DualClock:
    """Fail closed: the guard uses the larger of the file and db values. A file that exists but is
    unsafe or unparsable, with no db value to fall back on, reads as +inf (paid features refused with
    reason `clock` until the operator repairs it); a missing file falls back to the db value."""

    def __init__(self, file: ClockFile, db: SqliteClock):
        self.file, self.db = file, db

    def get(self) -> float | None:
        state, f = self.file.read()
        d = self.db.get()
        if state == "bad" and d is None:
            return float("inf")
        vals = [v for v in (f, d) if v is not None]
        return max(vals) if vals else None

    def advance(self, now: float) -> None:
        self.db.advance(now)
        state, _ = self.file.read()
        if state != "bad":  # leave a tampered file for the operator to see
            self.file.advance(now)


class LicenseState:
    """Current license of this process. Re-evaluated on install and every 30 s (A21)."""

    def __init__(self, env_token: str | None, file_path: str, clock_store, emit=None, verifier=None):
        self.env_token = env_token or None
        self.file_path = file_path
        self.clock_store = clock_store
        self.emit = emit or (lambda line, **kw: None)
        self.verifier = verifier
        self.instances_in_use = lambda: 1
        self.result = Result("none", "not_installed")
        self.source = None
        self._last_line = None

    def now(self) -> float:
        return time.time()

    def _verify(self, token, now, last_seen):
        fn = self.verifier or globals()["verify"]  # looked up per call (QA can force it to raise)
        try:
            return fn(token, now, last_seen)
        except Exception:  # noqa: BLE001 - a verifier exception counts as invalid; the LICENSE line says so
            return Result("invalid", "verifier_error")

    def evaluate(self, token: str | None) -> Result:
        now = self.now()
        return self._verify(token, now, self.clock_store.get())

    def refresh(self) -> Result:
        if self.env_token:
            token, source = self.env_token, "env"
        else:
            try:
                token = read_file(self.file_path)
            except (OSError, UnsafeFile):
                token = None
            source = "file" if token else None
        res = self.evaluate(token)
        if res.reason != "clock":
            self.clock_store.advance(self.now())
        self.result, self.source = res, source
        self._announce()
        return res

    def install(self, token: str) -> None:
        write_file(self.file_path, token)
        self.refresh()
        self.emit(
            f"event=license_installed status={self.result.status} kid={self.describe()['kid']}",
            event="license_installed",
            status=self.result.status,
        )

    def _announce(self):
        r = self.result
        if r.active:
            line = f"LICENSE status={r.status} plan={r.claims['plan']}: paid features on"
        else:
            line = f"LICENSE status={r.status} reason={r.reason}: paid features off; free features unaffected"
        if line != self._last_line:
            self._last_line = line
            self.emit(line, event="license", status=r.status, reason=r.reason)

    def has(self, feature: str) -> bool:
        return self.result.active and feature in features_of(self.result.claims)

    def max_instances(self) -> int:
        return self.result.claims["max_instances"] if self.result.active else 1

    def describe(self) -> dict:
        return describe(self.result, self.now(), self.source, self.instances_in_use())
