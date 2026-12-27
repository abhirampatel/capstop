import logging
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from aiohttp.abc import AbstractAccessLogger

SECRET_QUERY = {"key", "api_key", "token", "secret"}
CLIENT_TOK_RE = re.compile(r"capstop_cli_[A-Za-z0-9_-]+")
QUERY_RE = re.compile(r"([?&](?:key|api_key|token|secret)=)([^&\s]*)", re.IGNORECASE)
AUTH_RE = re.compile(
    r"""((?:b?['"])?Authorization['"]?\s*[:=,]\s*(?:b?['"])?Bearer\s+)[^\s'"]+""",
    re.IGNORECASE,
)
HDR_RE = re.compile(
    r"""((?:b?['"])?(?:x-api-key|x-goog-api-key|anthropic-workspace-id|x-client-token)['"]?\s*[:=,]\s*(?:b?['"])?)[^\s'"]+""",
    re.IGNORECASE,
)


def redact_url(url: str) -> str:
    try:
        parts = urlsplit(url)
    except ValueError:
        return QUERY_RE.sub(r"\1REDACTED", url)
    if not parts.query:
        return url
    q = []
    for k, v in parse_qsl(parts.query, keep_blank_values=True):
        q.append((k, "REDACTED" if k.lower() in SECRET_QUERY else v))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), parts.fragment))


# Literal values registered at start (signed-webhook URL query/fragment, its secret); never logged.
LITERALS: set[str] = set()


def add_literal(value: str | None) -> None:
    if value and len(value) >= 4:
        LITERALS.add(value)


def strip_query(url: str | None) -> str | None:
    """`https://h/p?<redacted>#<redacted>`: receivers often put a token in the query or fragment."""
    if not url:
        return url
    try:
        parts = urlsplit(url)
    except ValueError:
        return "<redacted>"
    out = urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    if parts.query or "?" in url:
        out += "?<redacted>"
    if parts.fragment or "#" in url:
        out += "#<redacted>"
    return out


def redact_text(text: str) -> str:
    for lit in LITERALS:
        if lit in text:
            text = text.replace(lit, "<redacted>")
    text = QUERY_RE.sub(r"\1REDACTED", text)
    text = AUTH_RE.sub(r"\1REDACTED", text)
    text = HDR_RE.sub(r"\1REDACTED", text)
    text = CLIENT_TOK_RE.sub("capstop_cli_REDACTED", text)
    return text


class RedactFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:  # noqa: BLE001
            msg = str(record.msg)
        record.msg = redact_text(msg)
        record.args = ()
        if record.exc_text:
            record.exc_text = redact_text(record.exc_text)
        return True


def install_redact_filters() -> None:
    f = RedactFilter()
    for name in ("capstop", "aiohttp", "aiohttp.access", "aiohttp.client", "aiohttp.server"):
        lg = logging.getLogger(name)
        if not any(isinstance(x, RedactFilter) for x in lg.filters):
            lg.addFilter(f)


class RedactingAccessLogger(AbstractAccessLogger):
    """Access logger that never writes the query string or auth headers."""

    def log(self, request, response, time):
        try:
            peer = request.remote or "-"
            self.logger.info("%s %s %s %s", peer, request.method, request.path, response.status)
        except Exception:  # noqa: BLE001,S110
            pass
