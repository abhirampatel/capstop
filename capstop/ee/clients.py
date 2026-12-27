# SPDX-License-Identifier: LicenseRef-Capstop-Commercial
"""client_budgets: GET/PUT /api/clients*, POST/DELETE /api/clients/{id}/token."""

import hashlib
import json
import re
import secrets
from decimal import Decimal

from aiohttp import web

from ..dashboard import ceiling_err, err, parse_cap, parse_limit
from ..ledger import NANO, iso, valid_period

CLIENT_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
MAX_NAME_LEN = 120


def mint_token() -> tuple[str, str]:
    raw = "capstop_cli_" + secrets.token_urlsafe(32)
    return raw, hashlib.sha256(raw.encode("utf-8")).hexdigest()


async def list_clients(req: web.Request, ledger, state):
    period = req.query.get("period") or ledger.period_at()
    if not valid_period(period):
        return err(400, "invalid_request", param="period")
    try:
        limit = parse_limit(req)
    except ValueError:
        return err(400, "invalid_request", param="limit")
    try:
        rows, nxt = ledger.list_clients(period=period, limit=limit, cursor=req.query.get("cursor"))
    except ValueError:
        return err(400, "invalid_request", param="cursor")
    return web.json_response({"clients": rows, "period": period, "next_cursor": nxt})


async def get_client(req: web.Request, ledger, state):
    period = req.query.get("period") or ledger.period_at()
    if not valid_period(period):
        return err(400, "invalid_request", param="period")
    c = ledger.get_client(req.match_info["id"], period=period)
    return web.json_response(c) if c else err(404, "client_not_found")


async def put_client(req: web.Request, ledger, state):
    client_id = req.match_info["id"]
    if not CLIENT_ID.fullmatch(client_id):
        return err(400, "invalid_client_id")
    try:
        body = json.loads(await req.read())
    except ValueError:
        return err(400, "invalid_request")
    if not isinstance(body, dict):
        return err(400, "invalid_request")
    cap = None
    if "cap_usd" in body:
        try:
            cap = parse_cap(body["cap_usd"])
        except ValueError:
            return err(400, "invalid_cap")
        ceiling = Decimal(state["max_global_cap_usd"])
        if cap > ceiling:
            return ceiling_err("client", "max_global_cap_usd", ceiling, client_id=client_id)
    name = None
    if "name" in body:
        if not isinstance(body["name"], str) or len(body["name"]) > MAX_NAME_LEN:
            return err(400, "invalid_request", param="name")
        name = body["name"]
    require_token = None
    if "require_token" in body:
        if not isinstance(body["require_token"], bool):
            return err(400, "invalid_request", param="require_token")
        require_token = body["require_token"]
    if cap is None and ledger.get_client(client_id) is None:
        return err(400, "invalid_request", param="cap_usd")
    cap_n = int(cap * NANO) if cap is not None else None
    return web.json_response(ledger.put_client(client_id, cap_n, name=name, require_token=require_token))


async def post_client_token(req: web.Request, ledger, state):
    client_id = req.match_info["id"]
    raw, digest = mint_token()
    ts = ledger.set_client_token(client_id, digest)
    if ts is None:
        return err(404, "client_not_found")
    return web.json_response(
        {"client_id": client_id, "token": raw, "created_at": iso(ts)},
        headers={"Cache-Control": "no-store"},
    )


async def delete_client_token(req: web.Request, ledger, state):
    client_id = req.match_info["id"]
    if not ledger.revoke_client_token(client_id):
        return err(404, "client_not_found")
    return web.Response(status=204)
