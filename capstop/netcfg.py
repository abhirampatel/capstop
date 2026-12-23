"""S1: CAPSTOP_PUBLIC_ORIGIN and CAPSTOP_TRUSTED_PROXY parsing (one-line errors, no traceback)."""

import ipaddress
from urllib.parse import urlsplit

WILDCARD = {"0.0.0.0", "::", "*", ""}


class ConfigError(ValueError):
    pass


def parse_public_origin(raw: str | None):
    """-> (origin, hosts) where origin is `scheme://host[:port]` and hosts are the Host header forms."""
    if raw is None or raw == "":
        return None, set()
    val = raw.strip()
    bad = ConfigError(
        "CAPSTOP_PUBLIC_ORIGIN must be http(s)://host[:port] with a real host (not 0.0.0.0, ::, * or empty)"
    )
    if "*" in val:
        raise bad
    try:
        p = urlsplit(val)
        port = p.port
    except ValueError:
        raise bad from None
    host = (p.hostname or "").lower()
    if (
        p.scheme not in ("http", "https")
        or host in WILDCARD
        or p.path not in ("", "/")
        or p.query
        or p.username
    ):
        raise bad
    try:
        if ipaddress.ip_address(host).is_unspecified:
            raise bad
    except ValueError:
        pass
    shown = f"[{host}]" if ":" in host else host
    default = 443 if p.scheme == "https" else 80
    netloc = shown if port in (None, default) else f"{shown}:{port}"
    hosts = {netloc, f"{shown}:{port or default}"}
    if port in (None, default):
        hosts.add(shown)
    return f"{p.scheme}://{netloc}", hosts


def parse_trusted_proxy(raw: str | None):
    """-> one ip_address or None. Wider than /32 (IPv4) or /128 (IPv6) is refused (G6)."""
    if raw is None or raw.strip() == "":
        return None
    try:
        net = ipaddress.ip_network(raw.strip(), strict=True)
    except ValueError:
        raise ConfigError("CAPSTOP_TRUSTED_PROXY must be one IP address or a /32 (/128 for IPv6)") from None
    if net.num_addresses != 1:
        raise ConfigError(
            "CAPSTOP_TRUSTED_PROXY is wider than /32 (/128 for IPv6); give the proxy's single IP"
        )
    return net.network_address


def peer_ip(remote: str | None):
    if not remote:
        return None
    try:
        ip = ipaddress.ip_address(remote.split("%")[0])
    except ValueError:
        return None
    if ip.version == 6 and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip
