# SPDX-License-Identifier: LicenseRef-Capstop-Commercial
"""rebill_export: formula-safe RFC 4180 rebill CSV export for Agency clients."""

import calendar
import csv
import io
from datetime import date
from decimal import Decimal

from aiohttp import web

from ..dashboard import err
from ..ledger import NANO, valid_period

HEADER = [
    "client_id",
    "client_name",
    "period_start",
    "period_end",
    "provider",
    "model",
    "calls",
    "input_tokens",
    "output_tokens",
    "recorded_usd",
]
_FORMULA_RAW = ("=", "+", "-", "@", "\t", "\r", "\n")
_FORMULA_LEAD = ("=", "+", "-", "@")


def safe_cell(value: str) -> str:
    if not value:
        return value
    stripped = value.lstrip(" \t\r\n\v\f\x00")
    if value[0] in _FORMULA_RAW or (stripped and stripped[0] in _FORMULA_LEAD):
        return "'" + value
    return value


def resolve_range(
    period: str | None, date_from: str | None, date_to: str | None, default_period: str
) -> tuple[str, str]:
    if date_from is not None or date_to is not None:
        if not date_from or not date_to:
            raise ValueError("invalid_date_range")
        try:
            d0 = date.fromisoformat(date_from)
            d1 = date.fromisoformat(date_to)
        except ValueError:
            raise ValueError("invalid_date_range") from None
        if len(date_from) != 10 or len(date_to) != 10 or d0 > d1:
            raise ValueError("invalid_date_range")
        return date_from, date_to
    per = period or default_period
    if not valid_period(per):
        raise ValueError("invalid_date_range")
    year, month = int(per[:4]), int(per[5:7])
    last_day = calendar.monthrange(year, month)[1]
    return f"{year:04d}-{month:02d}-01", f"{year:04d}-{month:02d}-{last_day:02d}"


def format_usd6(cost_nano: int) -> str:
    return f"{Decimal(cost_nano) / Decimal(NANO):.6f}"


def build_csv(
    client_id: str, client_name: str, period_start: str, period_end: str, rows: list[dict]
) -> bytes:
    buf = io.StringIO(newline="")
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(HEADER)
    if rows:
        safe_cid = safe_cell(client_id)
        safe_name = safe_cell(client_name)
        tot_calls = tot_in = tot_out = tot_nano = 0
        for r in rows:
            calls = int(r["calls"])
            inp = int(r["input_tokens"])
            out = int(r["output_tokens"])
            nano = int(r["cost_nano"])
            tot_calls += calls
            tot_in += inp
            tot_out += out
            tot_nano += nano
            w.writerow(
                [
                    safe_cid,
                    safe_name,
                    period_start,
                    period_end,
                    safe_cell(r["provider"]),
                    safe_cell(r["model"]),
                    calls,
                    inp,
                    out,
                    format_usd6(nano),
                ]
            )
        w.writerow(
            [
                safe_cid,
                safe_name,
                period_start,
                period_end,
                "TOTAL",
                "",
                tot_calls,
                tot_in,
                tot_out,
                format_usd6(tot_nano),
            ]
        )
    return buf.getvalue().encode("utf-8")


def export_csv_bytes(ledger, client_id: str, period_start: str, period_end: str) -> bytes | None:
    client = ledger.get_client(client_id)
    if client is None:
        return None
    rows = ledger.client_usage_summary(client_id, period_start, period_end)
    return build_csv(client_id, client["name"], period_start, period_end, rows)


async def export_client_csv(req: web.Request, ledger, state):
    client_id = req.match_info["id"]
    try:
        p_start, p_end = resolve_range(
            req.query.get("period"),
            req.query.get("from"),
            req.query.get("to"),
            ledger.period_at(),
        )
    except ValueError:
        return err(400, "invalid_date_range")
    payload = export_csv_bytes(ledger, client_id, p_start, p_end)
    if payload is None:
        return err(404, "client_not_found")
    fname = f"capstop-{client_id}-{p_start}-to-{p_end}.csv"
    return web.Response(
        body=payload,
        status=200,
        headers={
            "Content-Type": "text/csv; charset=utf-8",
            "Content-Disposition": f'attachment; filename="{fname}"',
            "Cache-Control": "no-store",
        },
    )
