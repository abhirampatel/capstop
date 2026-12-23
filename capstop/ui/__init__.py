"""Static files for the local dashboard at /ui (T2-11, Frontend).

This module only renders the page. It does not decide *whether* to embed the
token; that is Backend's H1 predicate (T2-10). Backend wiring, per
docs/dashboard-api.md v2:

    GET /ui             -> render_index(token if h1_predicate(req) else None)
    GET /ui/assets/{f}  -> file from ASSETS_DIR (see asset_path)

with the H9 headers (SECURITY_HEADERS) on both.
"""

from __future__ import annotations

import html
from pathlib import Path

UI_DIR = Path(__file__).resolve().parent
ASSETS_DIR = UI_DIR / "assets"
_PLACEHOLDER = "<!--CAPSTOP_TOKEN_META-->"

# H9 / C1.10, copied from docs/dashboard-api.md v2 "Response headers".
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'self'",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}

CONTENT_TYPES = {
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".woff2": "font/woff2",
    ".txt": "text/plain; charset=utf-8",
}


def render_index(token: str | None) -> bytes:
    """The /ui document. `token` is embedded as <meta name="capstop-token"> only if given.

    Nothing else is injected: mode, ceilings and global spend come from GET /api/status.
    """
    page = (UI_DIR / "index.html").read_text(encoding="utf-8")
    meta = f'<meta name="capstop-token" content="{html.escape(token, quote=True)}">' if token else ""
    return page.replace(_PLACEHOLDER, meta, 1).encode("utf-8")


def asset_path(name: str) -> Path | None:
    """Resolve /ui/assets/<name> to a file inside ASSETS_DIR, or None (404). No traversal."""
    if not name or "\\" in name or name.startswith("/"):
        return None
    p = (ASSETS_DIR / name).resolve()
    try:
        p.relative_to(ASSETS_DIR)
    except ValueError:
        return None
    if not p.is_file() or p.suffix not in CONTENT_TYPES:
        return None
    return p
