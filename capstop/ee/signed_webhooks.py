# SPDX-License-Identifier: LicenseRef-Capstop-Commercial
"""signed_webhooks (paid, T3-14): HMAC-signed event webhooks with retry.

Header `Capstop-Signature: t=<unix>,v1=<hex HMAC-SHA256(secret, "<t>.<raw body>")>`. Up to 5 attempts
with exponential backoff (1, 2, 4, 8 s). Same SSRF rules as the slice 2 alert webhook (validated URL,
public address pinned, no redirects). The slice 2 alert webhook is unchanged and stays free.
"""

import asyncio
import hashlib
import hmac
import json
import logging
import socket
import time
import uuid
from urllib.parse import urlparse

import aiohttp

from ..alerts import LOOPBACK_HTTP, InvalidWebhook, _ip_ok, _PinResolver, resolve, validate_webhook_url

log = logging.getLogger("capstop")
MAX_ATTEMPTS = 5


def sign(secret: str, t: int, body: bytes) -> str:
    mac = hmac.new(secret.encode(), f"{t}.".encode() + body, hashlib.sha256).hexdigest()
    return f"t={t},v1={mac}"


async def post_once(url: str, body: bytes, headers: dict, resolver=socket.getaddrinfo) -> int:
    validate_webhook_url(url, resolver=resolver)
    p = urlparse(url)
    ips = resolve(p.hostname, resolver=resolver)
    allow_loopback = p.scheme == "http" and p.hostname in LOOPBACK_HTTP
    if not all(_ip_ok(ip, allow_loopback) for ip in ips):
        raise InvalidWebhook("address")
    connector = aiohttp.TCPConnector(resolver=_PinResolver(str(ips[0])))
    try:
        async with (
            aiohttp.ClientSession(
                trust_env=False, timeout=aiohttp.ClientTimeout(total=5), connector=connector
            ) as s,
            s.post(url, data=body, headers={**headers, "Host": p.netloc}, allow_redirects=False) as r,
        ):
            await r.content.read(2048)
            return r.status
    finally:
        await connector.close()


async def deliver(
    url: str, secret: str, payloads: list[dict], post=post_once, sleep=asyncio.sleep
) -> list[bool]:
    """Send each alert payload as a signed event. -> delivered flag per payload."""
    out = []
    for p in payloads:
        body = json.dumps(
            {"id": "evt_" + uuid.uuid4().hex, "type": "alert.fired", "data": p}, separators=(",", ":")
        ).encode()
        ok = False
        for attempt in range(MAX_ATTEMPTS):
            headers = {
                "Content-Type": "application/json",
                "Capstop-Signature": sign(secret, int(time.time()), body),
            }
            try:
                status = await post(url, body, headers)
                ok = 200 <= status < 300
            except Exception:  # noqa: BLE001 - network/SSRF refusal: retry, never raise into the proxy
                ok = False
            if ok:
                break
            if attempt < MAX_ATTEMPTS - 1:
                await sleep(2**attempt)
        if not ok:
            log.info("signed webhook failed after %d attempts", MAX_ATTEMPTS,
                     extra={"fields": {"event": "signed_webhook_failed"}})  # fmt: skip
        out.append(ok)
    return out
