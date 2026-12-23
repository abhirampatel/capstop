"""Configuration: CLI, then CAPSTOP_* env, then --config file, then defaults (T3-08).

A bad value exits non-zero with one stderr line naming the variable, never a traceback.
Secrets (dashboard token, license, DSN password, Stripe values) are never printed.
"""

import json
import math
import os
from importlib.resources import files

from .netcfg import ConfigError
from .redact import strip_query
from .token import _reason as file_reason


def _float(v):
    f = float(v)
    if not math.isfinite(f) or f < 0:
        raise ValueError
    return f


def _int(v):
    if isinstance(v, bool):
        raise TypeError
    if isinstance(v, float):
        if not v.is_integer():
            raise ValueError
        v = int(v)
    return int(v)


def _port(v):
    n = _int(v)
    if not 0 < n < 65536:
        raise ValueError
    return n


def _pos_int(v):
    n = _int(v)
    if n <= 0:
        raise ValueError
    return n


def _str(v):
    if not isinstance(v, str):
        raise TypeError
    return v


def _bool(v):
    if isinstance(v, bool):
        return v
    s = str(v).strip().lower()
    if s in ("1", "true", "on", "yes"):
        return True
    if s in ("0", "false", "off", "no"):
        return False
    raise ValueError


def _choice(*opts):
    def f(v):
        s = str(v).strip().lower()
        if s not in opts:
            raise ValueError
        return s

    return f


def _onoff(v):
    return "on" if _bool(v) else "off"


# key: (default, parser, secret)
SCHEMA = {
    "db": ("capstop.db", _str, False),
    "prices": (str(files("capstop") / "prices.json"), _str, False),
    "upstream": (None, _str, False),
    "anthropic_upstream": ("https://api.anthropic.com", _str, False),
    "gemini_upstream": ("https://generativelanguage.googleapis.com", _str, False),
    "host": ("127.0.0.1", _str, False),
    "port": (8787, _port, False),
    "allow_remote": (False, _bool, False),
    "default_cap_usd": (1.0, _float, False),
    "default_max_tokens": (4096, _pos_int, False),
    "max_cap_usd": (10.0, _float, False),
    "max_global_cap_usd": (1000.0, _float, False),
    "global_cap_usd": (100.0, _float, False),
    "month_cap_usd": (None, _float, False),
    "timezone": ("Asia/Calcutta", _str, False),
    "token_file": (None, _str, False),
    "ledger": ("sqlite", _choice("sqlite", "postgres"), False),
    "database_url": (None, _str, True),
    "dashboard_token": (None, _str, True),
    "log_format": ("text", _choice("text", "json"), False),
    "metrics": ("off", _onoff, False),
    "license": (None, _str, True),
    "license_file": (None, _str, False),
    "reservation_ttl_s": (900, _pos_int, False),
    "upstream_read_timeout_s": (600, _pos_int, False),
    "upstream_stream_timeout_s": (None, _pos_int, False),
    "upstream_connect_timeout_s": (10, _pos_int, False),
    "instance_ttl_s": (45, _pos_int, False),
    "instance_id": (None, _str, False),
    "public_origin": (None, _str, False),
    "trusted_proxy": (None, _str, False),
    "billing": ("off", _onoff, False),
    "signed_webhook_url": (None, _str, False),
    "signed_webhook_secret": (None, _str, True),
    # T3-15 billing (G4 names): read only when CAPSTOP_BILLING=on, never printed otherwise
    "stripe_webhook_secret": (None, _str, True),
    "stripe_secret_key": (None, _str, True),
    "stripe_publishable_key": (None, _str, False),
    "stripe_price_pro": (None, _str, False),
    "stripe_price_team": (None, _str, False),
    "stripe_api_base": ("https://api.stripe.com", _str, False),
    "license_signing_key_file": (None, _str, True),  # S4: the path is redacted too
}
BILLING_KEYS = frozenset(k for k in SCHEMA if k.startswith("stripe_") or k == "license_signing_key_file")
# env name differs from CAPSTOP_<KEY> (the dashboard calls it the default *run* cap)
ENV_NAMES = {"default_cap_usd": "CAPSTOP_DEFAULT_RUN_CAP_USD"}


def env_name(key: str) -> str:
    return ENV_NAMES.get(key, "CAPSTOP_" + key.upper())


def build(cli: dict, config_path: str | None, environ=None) -> tuple[dict, dict]:
    """-> (cfg, origin) where origin[key] is 'cli' | 'env' | 'file' | 'default'."""
    environ = os.environ if environ is None else environ
    file_cfg = {}
    if config_path:
        try:
            with open(config_path) as f:
                file_cfg = json.load(f)
        except (OSError, ValueError):
            raise ConfigError(f"--config {config_path}: cannot read a JSON object") from None
        if not isinstance(file_cfg, dict):
            raise ConfigError(f"--config {config_path}: cannot read a JSON object")
    cfg, origin = {}, {}
    billing_first = sorted(SCHEMA, key=lambda k: k != "billing")
    for key in billing_first:
        default, parse, _secret = SCHEMA[key]
        if key in BILLING_KEYS and cfg["billing"] != "on":
            cfg[key], origin[key] = None, "default"  # billing off: the value is never read (check 18)
            continue
        env = environ.get(env_name(key))
        if cli.get(key) is not None:
            raw, src = cli[key], "cli"
        elif env is not None and env != "":
            raw, src = env, "env"
        elif key in file_cfg and file_cfg[key] is not None:
            raw, src = file_cfg[key], "file"
        else:
            cfg[key], origin[key] = default, "default"
            continue
        try:
            cfg[key] = parse(raw)
        except (ValueError, TypeError, OverflowError):
            raise ConfigError(f"{env_name(key)} has an invalid value ({src})") from None
        origin[key] = src
    if origin.get("signed_webhook_secret") == "file":
        # same rule as the dashboard token file: 0600, owned by this uid, not a symlink
        why = file_reason(config_path)
        if why:
            raise ConfigError(
                f"--config {config_path} holds CAPSTOP_SIGNED_WEBHOOK_SECRET but is unsafe ({why}); "
                "chmod 600 it or use the env var"
            )
    if isinstance(file_cfg.get("alerts"), dict):
        cfg["alerts"] = file_cfg["alerts"]
    if cfg["upstream_stream_timeout_s"] is None:
        cfg["upstream_stream_timeout_s"] = cfg["upstream_read_timeout_s"]
    return cfg, origin


INSTANCE_TTL_FLOOR_S = 30


def check_instance_ttl(cfg: dict) -> None:
    """M2: a short liveness TTL makes peers look dead between heartbeats and defeats the instance limit."""
    beat = min(15.0, cfg["reservation_ttl_s"] / 3)  # the heartbeat period (proxy.py)
    need = max(INSTANCE_TTL_FLOOR_S, 2 * beat)
    if cfg["instance_ttl_s"] < need:
        raise ConfigError(
            f"CAPSTOP_INSTANCE_TTL_S={cfg['instance_ttl_s']} must be at least {need:g} "
            f"(2x the {beat:g} s heartbeat, and never under {INSTANCE_TTL_FLOOR_S} s)"
        )


def check_ttl(cfg: dict) -> None:
    """S2: TTL must exceed connect + the longer of the read and stream timeouts."""
    need = cfg["upstream_connect_timeout_s"] + max(
        cfg["upstream_read_timeout_s"], cfg["upstream_stream_timeout_s"]
    )
    if cfg["reservation_ttl_s"] <= need:
        raise ConfigError(
            f"CAPSTOP_RESERVATION_TTL_S={cfg['reservation_ttl_s']} must be greater than "
            f"CAPSTOP_UPSTREAM_CONNECT_TIMEOUT_S + max(CAPSTOP_UPSTREAM_READ_TIMEOUT_S, "
            f"CAPSTOP_UPSTREAM_STREAM_TIMEOUT_S) = {need}"
        )


def dump(cfg: dict) -> list[str]:
    """Redacted `CAPSTOP_X=value` lines. Billing values are never read here (billing off by default)."""
    out = []
    for key, (_d, _p, secret) in SCHEMA.items():
        if key in BILLING_KEYS and cfg.get("billing") != "on":
            continue
        v = cfg.get(key)
        if secret and v:
            v = "<redacted>"
        elif key == "signed_webhook_url" and v:
            v = strip_query(v)
        out.append(f"{env_name(key)}={'' if v is None else v}")
    return out
