# SPDX-License-Identifier: LicenseRef-Capstop-Commercial
"""team_budgets: GET /api/teams, GET/PUT /api/teams/{id} (Slice 3 API contract)."""

import json
import re
from decimal import Decimal

from aiohttp import web

from ..dashboard import ceiling_err, err, parse_cap, parse_limit
from ..ledger import NANO

TEAM_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
MAX_AGENTS = 1000
MAX_AGENT_ID = 200


async def list_teams(req: web.Request, ledger, state):
    try:
        limit = parse_limit(req)
    except ValueError:
        return err(400, "invalid_request", param="limit")
    try:
        rows, nxt = ledger.list_teams(limit=limit, cursor=req.query.get("cursor"))
    except ValueError:
        return err(400, "invalid_request", param="cursor")
    return web.json_response({"teams": rows, "next_cursor": nxt})


async def get_team(req: web.Request, ledger, state):
    t = ledger.get_team(req.match_info["id"])
    return web.json_response(t) if t else err(404, "team_not_found")


async def put_team(req: web.Request, ledger, state):
    team_id = req.match_info["id"]
    if not TEAM_ID.fullmatch(team_id):
        return err(400, "invalid_request", param="team_id")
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
            return ceiling_err("team", "max_global_cap_usd", ceiling, team_id=team_id)
    agents = None
    if "agent_ids" in body:
        agents = body["agent_ids"]
        if (
            not isinstance(agents, list)
            or len(agents) > MAX_AGENTS
            or not all(isinstance(a, str) and 0 < len(a) <= MAX_AGENT_ID for a in agents)
            or len(set(agents)) != len(agents)
        ):
            return err(400, "invalid_request", param="agent_ids")
        for agent, other in ledger.team_of(agents).items():
            if other != team_id:
                return err(400, "agent_in_other_team", agent_id=agent, team_id=other)
    if cap is None and ledger.get_team(team_id) is None:
        return err(400, "invalid_request", param="cap_usd")
    cap_n = int(cap * NANO) if cap is not None else None
    return web.json_response(ledger.put_team(team_id, cap_n, agents))
