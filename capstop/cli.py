import argparse
import json
import logging
import os
import re
import secrets
import socket
import sys
from decimal import Decimal, InvalidOperation
from urllib.parse import urlparse

from aiohttp import web

from . import edition, logs
from .alerts import InvalidWebhook, validate_webhook_url
from .config import build, check_instance_ttl, check_ttl, dump, env_name
from .ledger import NANO, Ledger, iso, valid_period
from .license import ClockFile, DualClock, LicenseState, SqliteClock, UnsafeFile, read_file
from .license import kids as license_kids
from .netcfg import ConfigError, parse_public_origin, parse_trusted_proxy
from .prices import load_prices
from .proxy import make_app
from .token import load_or_create, token_path

LOOPBACK = {"127.0.0.1", "localhost", "::1"}
CLI_KEYS = {
    "db", "prices", "upstream", "anthropic_upstream", "gemini_upstream", "host", "port", "default_cap_usd",
    "default_max_tokens", "max_cap_usd", "max_global_cap_usd", "global_cap_usd", "month_cap_usd", "timezone",
    "token_file",
}  # fmt: skip


def config(args) -> dict:
    cli = {k: v for k, v in vars(args).items() if k in CLI_KEYS}
    if getattr(args, "allow_remote", False):
        cli["allow_remote"] = True
    try:
        cfg, origin = build(cli, getattr(args, "config", None))
    except ConfigError as e:
        raise SystemExit(f"capstop: {e}") from None
    cfg["_origin"] = origin
    return cfg


def license_state(cfg: dict, emit, clock_store=None) -> LicenseState:
    data = os.path.dirname(os.path.abspath(cfg["db"])) or "."
    path = cfg["license_file"] or os.path.join(data, "capstop.license")
    store = clock_store or DualClock(ClockFile(os.path.join(data, "license_clock")), SqliteClock(cfg["db"]))
    return LicenseState(cfg["license"], path, store, emit)


def open_ledger(cfg: dict, instance_id: str):
    """SQLite (default) or Postgres (T3-09). Postgres is migrated at start when the role may; otherwise
    /readyz reports schema_outdated until `capstop db migrate` runs."""
    if cfg["ledger"] == "sqlite":
        return Ledger(
            cfg["db"],
            timezone=cfg["timezone"],
            month_cap_usd=cfg["month_cap_usd"],
            instance_id=instance_id,
            reservation_ttl_s=cfg["reservation_ttl_s"],
        )
    if not cfg["database_url"]:
        raise ConfigError("CAPSTOP_DATABASE_URL is required when CAPSTOP_LEDGER=postgres")
    from .pg_ledger import PgLedger

    return PgLedger(
        cfg["database_url"],
        timezone=cfg["timezone"],
        month_cap_usd=cfg["month_cap_usd"],
        instance_id=instance_id,
        reservation_ttl_s=cfg["reservation_ttl_s"],
        instance_ttl_s=cfg["instance_ttl_s"],
    )


def db_cmd(cfg: dict) -> None:
    try:
        led = open_ledger(cfg, "migrate")
    except (ValueError, ConfigError) as e:
        raise SystemExit(f"capstop: {e}") from None
    if led.kind != "postgres":
        print("sqlite ledger: migrated on open")
        return
    try:
        print(f"schema version {led.migrate()}")
    except led.errors as e:
        raise SystemExit(f"capstop: migrate failed: {type(e).__name__}") from None


def license_cmd(args, cfg) -> None:
    if args.action == "kids":
        for kid in sorted(license_kids()):
            print(kid)
        return
    lic = license_state(cfg, lambda *a, **k: None)
    if lic.env_token:
        token, lic.source = lic.env_token, "env"
    else:
        try:
            token = read_file(lic.file_path)
        except (OSError, UnsafeFile):
            token = None
        lic.source = "file" if token else None
    lic.result = lic.evaluate(token)
    d = lic.describe()
    for k in (
        "status",
        "reason",
        "plan",
        "features",
        "max_instances",
        "expires_at",
        "days_left",
        "kid",
        "source",
    ):
        v = ", ".join(d[k]) if k == "features" else d[k]
        print(f"{k}: {'-' if v in (None, '') else v}")


def clients_cmd(args, cfg: dict) -> None:
    feature = "rebill_export" if args.action == "export" else "client_budgets"
    led = open_ledger(cfg, "cli")
    clock_store = None
    if cfg["ledger"] == "postgres":
        from .pg_ledger import ClockStore

        clock_store = ClockStore(led)
    lic = license_state(cfg, lambda *a, **k: None, clock_store=clock_store)
    lic.refresh()
    mod = edition.module(feature, lic)
    if mod is None:
        print(f"license_required: {feature}", file=sys.stderr)
        raise SystemExit(1)

    if args.action == "list":
        period = args.period or led.period_at()
        if not valid_period(period):
            raise SystemExit("invalid period (expected YYYY-MM)")
        rows, _ = led.list_clients(period=period, limit=1000)
        print(json.dumps({"clients": rows, "period": period}, indent=2))
        return

    if args.action == "set":
        if not re.fullmatch(r"^[A-Za-z0-9._-]{1,64}$", args.client_id):
            raise SystemExit("invalid_client_id")
        try:
            cap = Decimal(str(args.cap_usd))
        except InvalidOperation:
            raise SystemExit("invalid_cap") from None
        if not cap.is_finite() or cap < 0:
            raise SystemExit("invalid_cap")
        ceiling = Decimal(str(cfg["max_global_cap_usd"]))
        if cap > ceiling:
            raise SystemExit(f"cap_above_ceiling (max_global_cap_usd={ceiling})")
        if args.name is not None and len(args.name) > 120:
            raise SystemExit("invalid name (max 120 chars)")
        req_tok = True if args.require_token else (False if args.no_require_token else None)
        res = led.put_client(args.client_id, int(cap * NANO), name=args.name, require_token=req_tok)
        print(json.dumps(res, indent=2))
        return

    if args.action == "token":
        if args.revoke:
            if not led.revoke_client_token(args.client_id):
                raise SystemExit(f"client_not_found: {args.client_id}")
            print(json.dumps({"client_id": args.client_id, "revoked": True}, indent=2))
            return
        raw, digest = mod.mint_token()
        ts = led.set_client_token(args.client_id, digest)
        if ts is None:
            raise SystemExit(f"client_not_found: {args.client_id}")
        print(json.dumps({"client_id": args.client_id, "token": raw, "created_at": iso(ts)}, indent=2))
        return

    if args.action == "export":
        try:
            p_start, p_end = mod.resolve_range(args.period, args.date_from, args.date_to, led.period_at())
        except ValueError:
            raise SystemExit("invalid_date_range") from None
        payload = mod.export_csv_bytes(led, args.client_id, p_start, p_end)
        if payload is None:
            raise SystemExit(f"client_not_found: {args.client_id}")
        if args.out:
            with open(args.out, "wb") as f:
                f.write(payload)
        else:
            sys.stdout.buffer.write(payload)
            sys.stdout.buffer.flush()


def main(argv=None):
    ap = argparse.ArgumentParser(prog="capstop")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("serve", "runs", "fake"):
        p = sub.add_parser(name)
        p.add_argument("--config")
        p.add_argument("--db")
        p.add_argument("--port", type=int)
        p.add_argument("--host")
    s = sub.choices["serve"]
    s.add_argument("--upstream")
    s.add_argument("--prices")
    s.add_argument("--default-cap-usd", "--default-run-cap-usd", dest="default_cap_usd", type=float)
    s.add_argument("--default-max-tokens", type=int)
    s.add_argument("--max-cap-usd", type=float)
    s.add_argument("--max-global-cap-usd", type=float)
    s.add_argument("--global-cap-usd", type=float)
    s.add_argument("--allow-remote", action="store_true")
    s.add_argument("--token-file")
    s.add_argument("--rotate-token", action="store_true")
    s.add_argument("--timezone")
    s.add_argument("--month-cap-usd", type=float)
    s.add_argument("--anthropic-upstream")
    s.add_argument("--gemini-upstream")
    sub.choices["runs"].add_argument("run_id", nargs="?")
    lp = sub.add_parser("license", help="show the license status or the embedded key ids")
    lp.add_argument("action", choices=("status", "kids"))
    lp.add_argument("--config")
    lp.add_argument("--db")
    dp = sub.add_parser("db", help="ledger schema migrations")
    dp.add_argument("action", choices=("migrate",))
    dp.add_argument("--config")
    dp.add_argument("--db")
    cp = sub.add_parser("config", help="print the effective configuration (secrets redacted)")
    cp.add_argument("--config")
    cp.add_argument("--db")
    clp = sub.add_parser("clients", help="manage Agency clients and export rebill CSVs")
    clsub = clp.add_subparsers(dest="action", required=True)
    cl_list = clsub.add_parser("list")
    cl_list.add_argument("--period")
    cl_list.add_argument("--config")
    cl_list.add_argument("--db")
    cl_set = clsub.add_parser("set")
    cl_set.add_argument("client_id")
    cl_set.add_argument("--cap-usd", required=True)
    cl_set.add_argument("--name")
    cl_set.add_argument("--require-token", action="store_true")
    cl_set.add_argument("--no-require-token", action="store_true")
    cl_set.add_argument("--config")
    cl_set.add_argument("--db")
    cl_tok = clsub.add_parser("token")
    cl_tok.add_argument("client_id")
    cl_tok.add_argument("--rotate", action="store_true")
    cl_tok.add_argument("--revoke", action="store_true")
    cl_tok.add_argument("--config")
    cl_tok.add_argument("--db")
    cl_exp = clsub.add_parser("export")
    cl_exp.add_argument("client_id")
    cl_exp.add_argument("--period")
    cl_exp.add_argument("--from", dest="date_from")
    cl_exp.add_argument("--to", dest="date_to")
    cl_exp.add_argument("--out")
    cl_exp.add_argument("--config")
    cl_exp.add_argument("--db")
    sub.choices["fake"].add_argument("--prompt-tokens", type=int, default=1000)
    sub.choices["fake"].add_argument("--completion-tokens", type=int, default=500)
    sub.choices["fake"].add_argument("--stream-tokens", type=int)
    sub.choices["fake"].add_argument("--chunk-delay", type=float, default=0.0, help="seconds")
    args = ap.parse_args(argv)
    cfg = config(args)

    if args.cmd == "license":
        return license_cmd(args, cfg)
    if args.cmd == "clients":
        return clients_cmd(args, cfg)
    if args.cmd == "db":
        return db_cmd(cfg)
    if args.cmd == "config":
        print("\n".join(dump(cfg)))
        return
    if args.cmd == "runs":
        if not os.path.exists(cfg["db"]):
            raise SystemExit(f"no ledger at {cfg['db']}")
        led = Ledger(cfg["db"])
        rows = [led.get(args.run_id)] if args.run_id else led.all()
        if args.run_id and rows[0] is None:
            raise SystemExit(f"run not found: {args.run_id}")
        print(json.dumps(rows[0] if args.run_id else rows, indent=2))
        return
    if args.cmd == "fake":
        from .fake import Fake

        fake = Fake(
            args.prompt_tokens,
            args.completion_tokens,
            stream_tokens=args.stream_tokens,
            chunk_delay=args.chunk_delay,
        )
        web.run_app(fake.app(), host=cfg["host"], port=args.port or 9999, print=None)
        return
    serve(cfg, args)


def billing_routes(billing, cfg):
    if billing is None:
        return None
    bmod, settings = billing
    if cfg["ledger"] == "postgres":
        store = bmod.Store(dsn=cfg["database_url"])
    else:
        store = bmod.Store(sqlite_path=cfg["db"])
    return lambda app: bmod.make_routes(app, settings, store)


def serve(cfg: dict, args) -> None:
    allow_remote = cfg["allow_remote"]
    upstream = cfg["upstream"]
    try:
        public_origin, public_hosts = parse_public_origin(cfg["public_origin"])
        trusted_proxy = parse_trusted_proxy(cfg["trusted_proxy"])
        check_ttl(cfg)
        check_instance_ttl(cfg)
        if upstream is None:
            raise ConfigError("CAPSTOP_UPSTREAM (or --upstream) is required")
        signed = None
        if cfg["signed_webhook_url"]:
            if len((cfg["signed_webhook_secret"] or "").encode()) < 16:
                raise ConfigError("CAPSTOP_SIGNED_WEBHOOK_SECRET must be at least 16 bytes")
            try:
                validate_webhook_url(cfg["signed_webhook_url"])
            except InvalidWebhook:
                raise ConfigError("CAPSTOP_SIGNED_WEBHOOK_URL is not an allowed webhook URL") from None
            signed = (cfg["signed_webhook_url"], cfg["signed_webhook_secret"])
            # spec: the URL's query and fragment (often a receiver token) and the secret never reach a log
            from urllib.parse import urlsplit

            from .redact import add_literal

            parts = urlsplit(cfg["signed_webhook_url"])
            add_literal(parts.query)
            add_literal(parts.fragment)
            add_literal(cfg["signed_webhook_secret"])
        billing = None
        if cfg["billing"] == "on":
            bmod = edition.billing_module()
            if bmod is None:
                raise ConfigError("CAPSTOP_BILLING=on needs the commercial build (capstop/ee is not shipped)")
            billing = (bmod, bmod.validate(cfg))
        token = cfg["dashboard_token"]
        if token is not None and len(token.strip().encode()) < 16:
            raise ConfigError("CAPSTOP_DASHBOARD_TOKEN must be at least 16 bytes")
    except ConfigError as e:
        raise SystemExit(f"capstop: {e}") from None
    if cfg["host"] not in LOOPBACK and not allow_remote:
        raise SystemExit(f"capstop: refusing non-loopback bind {cfg['host']} without --allow-remote")
    origin = cfg["_origin"]
    for key in ("upstream", "anthropic_upstream", "gemini_upstream"):
        up = urlparse(cfg[key])
        if up.scheme not in ("http", "https") or not up.hostname:
            raise SystemExit(f"capstop: {env_name(key)} must be an http(s) URL")
        # an http:// upstream off loopback only from operator env/config, never a CLI flag (T3-08)
        if up.scheme != "https" and up.hostname not in LOOPBACK and origin[key] == "cli":
            raise SystemExit(
                f"capstop: --{key.replace('_', '-')} must be https unless it is 127.0.0.1/localhost"
            )
    try:
        prices = load_prices(cfg["prices"])
    except (OSError, ValueError, KeyError, TypeError, AttributeError, ArithmeticError) as e:
        raise SystemExit(
            f"capstop: cannot load prices file {cfg['prices']}: {type(e).__name__}: {e}"
        ) from None
    # random suffix: a restarted container keeps hostname and pid 1 but is a new instance (S3)
    instance_id = cfg["instance_id"] or f"{socket.gethostname()}-{os.getpid()}-{secrets.token_hex(3)}"
    logs.setup(cfg["log_format"], instance_id)
    try:
        led = open_ledger(cfg, instance_id)
    except (ValueError, ConfigError) as e:
        raise SystemExit(f"capstop: {e}") from None
    if led.kind == "postgres":
        try:
            led.migrate()
        except led.errors as e:  # unreachable DB or a runtime role without DDL: stay up, /readyz says why
            logs.emit(
                f"capstop: postgres migrate at start failed: {type(e).__name__}", event="migrate_failed"
            )
    alerts = cfg.get("alerts") or {}
    hook = alerts.get("webhook_url")
    if hook:
        try:
            validate_webhook_url(hook)
        except InvalidWebhook:
            raise SystemExit("capstop: invalid alerts.webhook_url") from None
        led.put_alert_config(hook, bool(alerts.get("desktop")))
    elif alerts.get("desktop"):
        led.put_alert_config(None, True)
    if token is None:
        user_db = cfg["db"] if cfg["_origin"]["db"] != "default" else None
        token = load_or_create(
            token_path(user_db, cfg["token_file"]),
            rotate=args.rotate_token,
            show=not (allow_remote or public_origin or trusted_proxy is not None),
        )
    from .redact import RedactingAccessLogger, install_redact_filters

    install_redact_filters()
    lic = license_state(cfg, logs.emit, getattr(led, "clock_store", None))
    lic.refresh()
    app = make_app(
        upstream,
        led,
        prices,
        cfg["default_cap_usd"],
        cfg["default_max_tokens"],
        cfg["max_cap_usd"],
        cfg["global_cap_usd"],
        frozenset(LOOPBACK | {cfg["host"]}),
        sock_read=(cfg["upstream_stream_timeout_s"], cfg["upstream_read_timeout_s"]),
        connect_timeout=cfg["upstream_connect_timeout_s"],
        reservation_ttl_s=cfg["reservation_ttl_s"],
        anthropic_upstream=cfg["anthropic_upstream"],
        gemini_upstream=cfg["gemini_upstream"],
        allow_remote=allow_remote,
        bind_host=cfg["host"],
        bind_port=cfg["port"],
        token=token,
        embed_token=cfg["dashboard_token"] is None,
        metrics=cfg["metrics"] == "on",
        signed_webhook=signed,
        billing=billing_routes(billing, cfg),
        max_global_cap_usd=cfg["max_global_cap_usd"],
        license_state=lic,
        public_origin=public_origin,
        public_hosts=frozenset(public_hosts),
        trusted_proxy=trusted_proxy,
    )
    if allow_remote or public_origin:
        logs.emit(
            "WARNING: bound off-loopback; the dashboard token will not be embedded; "
            "/runs and /ui are reachable on this address; "
            f"public origin is {public_origin or 'not set'}; /metrics is not public",
            event="warning",
        )
    logging.getLogger("capstop").info("listening on %s:%s", cfg["host"], cfg["port"])
    web.run_app(app, host=cfg["host"], port=cfg["port"], print=None, access_log_class=RedactingAccessLogger)


if __name__ == "__main__":
    main()
