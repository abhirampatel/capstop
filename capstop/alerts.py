"""Local alerts: 50/80/100% thresholds, H3 webhooks, optional desktop notice."""

import ipaddress
import logging
import shutil
import socket
import subprocess
from urllib.parse import urlparse

import aiohttp

from .ledger import usd

log = logging.getLogger("capstop")
THRESHOLDS = (50, 80, 100)
LOOPBACK_HTTP = {"127.0.0.1", "::1"}
CGNAT = ipaddress.ip_network("100.64.0.0/10")


class InvalidWebhook(ValueError):
    pass


def _host_of(url: str) -> str:
    p = urlparse(url)
    return (p.hostname or "") or ""


def _bad_literal(host: str) -> bool:
    h = host.strip("[]")
    if h.lower().startswith("0x") or h.isdigit():
        return True
    if h.count(".") == 0:
        return False
    parts = h.split(".")
    if not all(p != "" for p in parts):
        return True
    if all(p.isdigit() or (p.startswith("0") and False) for p in parts) or all(p.isdigit() for p in parts):
        if len(parts) != 4:
            return True
        if any(not p.isdigit() or int(p) > 255 or (len(p) > 1 and p[0] == "0") for p in parts):
            return True
    return False


def _ip_ok(ip: ipaddress.IPv4Address | ipaddress.IPv6Address, allow_loopback: bool) -> bool:
    if ip.version == 6 and getattr(ip, "ipv4_mapped", None) is not None:
        return _ip_ok(ip.ipv4_mapped, allow_loopback=False)
    if ip.is_loopback:
        return allow_loopback
    if ip.is_unspecified or ip.is_multicast or ip.is_link_local or ip.is_reserved or ip.is_private:
        return False
    if ip.version == 4 and ip in CGNAT:
        return False
    if ip.version == 4 and int(ip) == 0xFFFFFFFF:  # noqa: SIM103
        return False
    return True


def resolve(host: str, resolver=socket.getaddrinfo):
    infos = resolver(host, None, type=socket.SOCK_STREAM)
    ips = []
    for info in infos:
        addr = info[4][0]
        ips.append(ipaddress.ip_address(addr))
    if not ips:
        raise OSError("no addresses")
    return ips


def validate_webhook_url(url: str, *, resolve_dns: bool = True, resolver=socket.getaddrinfo) -> None:
    if url is None or url == "":
        raise InvalidWebhook("empty")
    try:
        p = urlparse(url)
    except ValueError as e:
        raise InvalidWebhook("parse") from e
    if p.scheme not in ("http", "https"):
        raise InvalidWebhook("scheme")
    if p.username is not None or p.password is not None or "@" in (p.netloc or ""):
        raise InvalidWebhook("userinfo")
    host = p.hostname
    if not host:
        raise InvalidWebhook("host")
    if host == "localhost":
        raise InvalidWebhook("localhost")
    if _bad_literal(host):
        raise InvalidWebhook("address")
    allow_loopback = p.scheme == "http" and host in LOOPBACK_HTTP
    if p.scheme == "http" and host not in LOOPBACK_HTTP:
        raise InvalidWebhook("http-loopback")
    # literal IPs are checked without DNS
    try:
        lit = ipaddress.ip_address(host)
    except ValueError:
        lit = None
    if lit is not None and not _ip_ok(lit, allow_loopback):
        raise InvalidWebhook("address")
    if not resolve_dns:
        return
    try:
        ips = resolve(host, resolver=resolver)
    except OSError:
        return  # DNS deferred to fire time
    for ip in ips:
        if not _ip_ok(ip, allow_loopback):
            raise InvalidWebhook("address")


def crossings(spent: int, cap: int | None) -> list[int]:
    if cap is None:
        return []
    if cap <= 0:
        return [100] if spent > 0 else []
    pct = spent * 100 / cap
    return [t for t in THRESHOLDS if pct >= t]


def alert_payload(scope, scope_id, period, threshold, spent_nano, cap_nano, fired_at) -> dict:
    return {
        "scope": scope,
        "scope_id": scope_id,
        "period": period,
        "threshold": threshold,
        "spent_usd": usd(spent_nano),
        "cap_usd": usd(cap_nano) if cap_nano is not None else None,
        "fired_at": fired_at,
    }


def log_alert(payload: dict) -> None:
    line = (
        f"ALERT scope={payload['scope']} period={payload['period']} "
        f"threshold={payload['threshold']} spent_usd={payload['spent_usd']} cap_usd={payload['cap_usd']}"
    )
    log.info(line)


def desktop_notify(payload: dict) -> None:
    exe = shutil.which("notify-send")
    if not exe:
        return
    try:
        subprocess.run(
            [exe, "Capstop", f"{payload['scope']} {payload['threshold']}%"],
            check=False,
            timeout=2,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        pass


class _PinResolver(aiohttp.abc.AbstractResolver):
    def __init__(self, ip: str):
        self.ip = ip

    async def resolve(self, host, port=0, family=socket.AF_INET):
        fam = socket.AF_INET6 if ":" in self.ip else socket.AF_INET
        return [
            {
                "hostname": host,
                "host": self.ip,
                "port": port,
                "family": fam,
                "proto": 0,
                "flags": socket.AI_NUMERICHOST,
            }
        ]

    async def close(self):
        return


async def fire_webhook(url: str, payload: dict, resolver=socket.getaddrinfo) -> None:
    validate_webhook_url(url, resolver=resolver)
    p = urlparse(url)
    host = p.hostname
    ips = resolve(host, resolver=resolver)
    allow_loopback = p.scheme == "http" and host in LOOPBACK_HTTP
    for ip in ips:
        if not _ip_ok(ip, allow_loopback):
            raise InvalidWebhook("address")
    pin = str(ips[0])
    timeout = aiohttp.ClientTimeout(total=2)
    connector = aiohttp.TCPConnector(resolver=_PinResolver(pin))
    try:
        async with (
            aiohttp.ClientSession(trust_env=False, timeout=timeout, connector=connector) as sess,
            sess.post(url, json=payload, allow_redirects=False, headers={"Host": p.netloc}) as resp,
        ):
            await resp.content.read(2048)
    finally:
        await connector.close()


def record_fires(ledger, scope, scope_id, period, spent, cap, *, desktop=False) -> list[dict]:
    """Insert new crossings, log ALERT, optional desktop. Webhook is posted by the caller after."""
    out = []
    for t in crossings(spent, cap):
        row = ledger.record_alert(scope, scope_id, period, t, spent, cap)
        if not row:
            continue
        payload = alert_payload(scope, scope_id, period, t, spent, cap, row["fired_at"])
        log_alert(payload)
        if desktop:
            desktop_notify(payload)
        out.append(payload)
    return out


async def deliver(webhook_url: str | None, payloads: list[dict]) -> None:
    if not webhook_url:
        return
    for payload in payloads:
        try:
            await fire_webhook(webhook_url, payload)
        except Exception:  # noqa: BLE001
            log.info("webhook failed")
