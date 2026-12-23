"""T3-10: offline license verifier, License shape, rollback guard, install file, CLI kids."""

import json
import os
import subprocess
import sys
from datetime import UTC, datetime

import pytest

from capstop import license as L

from .license_fixture import KEYS, b64u, token

NOW = datetime(2026, 11, 10, tzinfo=UTC).timestamp()


def v(tok, now=NOW, last=None):
    return L.check_token(tok, now, last, keys=KEYS)


def test_valid_expiring_expired():
    r = v(token())
    assert (r.status, r.reason) == ("valid", None)
    assert L.describe(r, NOW, "env")["days_left"] == 52
    r = v(token(expires_at="2026-11-20T00:00:00Z"))
    assert r.status == "expiring" and L.describe(r, NOW, "env")["days_left"] == 10
    r = v(token(expires_at="2026-11-01T00:00:00Z"))
    d = L.describe(r, NOW, "env")
    assert (d["status"], d["reason"], d["plan"]) == ("expired", "expired", "free")
    assert d["features"] and d["expires_at"] == "2026-11-01T00:00:00Z" and d["days_left"] == -9


@pytest.mark.parametrize(
    "tok,reason",
    [
        ("capstop1.%%%", "malformed"),
        ("eyJhbGciOiJub25lIn0.eyJ2IjoxfQ.", "malformed"),
        ("", "not_installed"),
    ],
)
def test_malformed(tok, reason):
    assert v(tok).reason == reason


def test_tamper_and_claims():
    good = token(plan="pro")
    pre, pb, sg = good.split(".")
    raw = L._b64u(pb)
    swapped = f"{pre}.{b64u(raw.replace(b'pro', b'team'))}.{sg}"
    assert v(swapped).reason == "bad_signature"
    assert v(token(seed=b"\x01" * 32)).reason == "bad_signature"
    assert v(token(kid="nope")).reason == "unknown_kid"
    assert v(token(aud="other")).reason == "wrong_aud"
    assert v(token(v=2)).reason == "bad_version"
    reser = json.dumps(json.loads(raw), indent=1).encode()
    assert v(f"{pre}.{b64u(reser)}.{sg}").reason == "bad_signature"
    short = good.rsplit(".", 1)[0] + "." + b64u(L._b64u(sg)[:32])
    assert v(short).status == "invalid"
    r = v(token(features=["everything"]))
    assert L.features_of(r.claims) == []


def test_clock_rollback_and_future_issue():
    assert v(token(), now=datetime(2026, 6, 1, tzinfo=UTC).timestamp(), last=NOW).reason == "clock"
    r = v(token(issued_at="2099-01-01T00:00:00Z", expires_at="2100-01-01T00:00:00Z"))
    assert r.reason == "future_issued_at"


def test_shape_never_leaks():
    for tok in (None, token(), token(expires_at="2026-11-01T00:00:00Z")):
        d = L.describe(v(tok), NOW, "file")
        assert set(d) == {
            "status", "reason", "plan", "features", "kid", "expires_at", "days_left",
            "max_instances", "instances_in_use", "source",
        }  # fmt: skip
        assert "capstop1." not in json.dumps(d) and "sub" not in d and "lic_id" not in d


def test_state_install_and_verifier_exception(tmp_path):
    lines = []
    clock = L.ClockFile(str(tmp_path / "license_clock"))
    st = L.LicenseState(None, str(tmp_path / "capstop.license"), clock, lambda line, **k: lines.append(line),
                        verifier=lambda t, n, last: L.check_token(t, n, last, keys=KEYS))  # fmt: skip
    st.now = lambda: NOW
    st.refresh()
    assert lines == ["LICENSE status=none reason=not_installed: paid features off; free features unaffected"]
    st.install(token())
    assert st.has("team_budgets") and st.describe()["source"] == "file"
    assert oct(os.stat(tmp_path / "capstop.license").st_mode & 0o777) == "0o600"
    assert clock.get() == NOW

    def boom(*a):
        raise RuntimeError("x")

    bad = L.LicenseState(token(), str(tmp_path / "x"), clock, verifier=boom)
    assert bad.refresh().reason == "verifier_error" and not bad.has("team_budgets")


def test_release_kids_have_no_test_kid():
    assert not [k for k in L.kids() if k.startswith("test-")]
    out = subprocess.run(
        [sys.executable, "-m", "capstop.cli", "license", "kids"], check=False, capture_output=True, text=True
    )
    assert out.returncode == 0 and "test-" not in out.stdout and out.stdout.strip()


def test_days_left_is_calendar_days_not_floored_seconds():
    """Check 47 under FAKETIME @2026-11-10: a few seconds (or hours) past midnight keeps 52 / 10 / -9."""
    for later in (5, 3600 * 13):
        now = NOW + later
        for exp, want in (
            ("2027-01-01T00:00:00Z", 52),
            ("2026-11-20T00:00:00Z", 10),
            ("2026-11-01T00:00:00Z", -9),
        ):
            r = v(token(expires_at=exp), now=now)
            assert L.describe(r, now, "env")["days_left"] == want, (later, exp)


RELEASE_1 = "750f1207f91cd6d285006de720790c7f667e25fd1a085280916be0bff6beb875"


def test_release_1_registered_and_is_a_valid_prime_order_point():
    from capstop import ed25519

    assert L.RELEASE_PUBLIC_KEYS == {"release-1": RELEASE_1}
    assert "release-pending" not in L.kids()
    pub = bytes.fromhex(RELEASE_1)
    assert len(pub) == 32
    p = ed25519._dec(pub)  # raises if not a canonical curve point
    ident = (0, 1, 1, 0)
    assert ed25519._enc(p) != ed25519._enc(ident)
    assert ed25519._enc(ed25519._mul(8, p)) != ed25519._enc(ident)  # not low-order
    assert ed25519._enc(ed25519._mul(ed25519._L, p)) == ed25519._enc(ident)


def test_test_key_signed_license_under_release_1_is_rejected():
    # The payload claims kid release-1 but is signed by the TEST private key.
    tok = token(kid="release-1")
    r = L.check_token(tok, NOW, keys=L.RELEASE_PUBLIC_KEYS)
    assert r.status == "invalid" and r.reason == "bad_signature"
    r = L.check_token(token(kid="no-such-kid"), NOW, keys=L.RELEASE_PUBLIC_KEYS)
    assert r.reason == "unknown_kid"


@pytest.fixture(params=[False, True], ids=["release", "test_image"])
def image(request, monkeypatch):
    """Simulate the test image by stubbing the marker check (the real file check is tested below
    and in tests/test_billing.py with a copied package)."""
    monkeypatch.setattr(L, "_test_image", lambda: request.param)
    monkeypatch.setattr(L, "_TEST_IMAGE_KIDS", dict(KEYS))  # this run's ephemeral test-1 key
    return request.param


def test_kids_is_single_source_test_kids_only_in_test_image(image):
    want = {"release-1", "test-1"} if image else {"release-1"}
    assert set(L.kids()) == want
    assert not hasattr(L, "TEST_IMAGE_KIDS")  # test kids reachable only via kids()
    if not image:
        assert L.kids() == {"release-1": RELEASE_1}


def test_test_signed_license_rejected_in_release_accepted_in_test_image(image):
    r = L.check_token(token(), NOW)  # signed by the TEST key, kid test-1
    if image:
        assert r.status == "valid"
    else:
        assert (r.status, r.reason) == ("invalid", "unknown_kid")


def test_marker_check_real_file_in_package_dir_only(tmp_path, monkeypatch):
    """_test_image(): only a real _test_image.py inside the package dir counts; symlinks out don't."""
    pkg = tmp_path / "capstop"
    pkg.mkdir()
    (pkg / "license.py").write_text("")
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "_test_image.py").write_text("# G1\n")
    monkeypatch.setattr(L, "__file__", str(pkg / "license.py"))

    assert L._test_image() is False  # no marker
    (pkg / "_test_image.py").symlink_to(outside / "_test_image.py")
    assert L._test_image() is False  # symlink pointing outside the package dir
    (pkg / "_test_image.py").unlink()
    (pkg / "_test_image.py").symlink_to(pkg / "missing.py")
    assert L._test_image() is False  # broken symlink
    (pkg / "_test_image.py").unlink()
    (pkg / "_test_image.py").mkdir()
    assert L._test_image() is False  # a directory, not a file
    (pkg / "_test_image.py").rmdir()
    (pkg / "_test_image.py").write_text("# G1\n")
    assert L._test_image() is True  # real file inside the package dir
