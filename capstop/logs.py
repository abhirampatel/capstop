"""stderr logging: the slice 1-2 text format by default, or one JSON object per line (T3-08).

JSON lines carry ts, level, event, instance_id and any structured fields given through
`extra={"fields": {...}}`. Headers and bodies are never logged.
"""

import json
import logging
import sys
import time
from datetime import UTC, datetime

INSTANCE = {"id": None, "json": False}


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        fields = getattr(record, "fields", None) or {}
        obj = {
            "ts": datetime.fromtimestamp(record.created, tz=UTC)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z"),
            "level": record.levelname.lower(),
            "event": fields.get("event") or getattr(record, "event", None) or "log",
            "instance_id": INSTANCE["id"],
        }
        obj.update({k: v for k, v in fields.items() if k != "event"})
        obj["msg"] = record.getMessage()
        return json.dumps(obj, default=str, separators=(",", ":"))


def setup(fmt: str, instance_id: str) -> None:
    INSTANCE.update(id=instance_id, json=fmt == "json")
    h = logging.StreamHandler(sys.stderr)
    if fmt == "json":
        h.setFormatter(JsonFormatter())
    else:
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [h]
    root.setLevel(logging.INFO)
    logging.getLogger("aiohttp.access").setLevel(logging.INFO)
    logging.getLogger("aiohttp.server").setLevel(logging.CRITICAL)


def emit(line: str, event: str = "notice", **fields) -> None:
    """A bare stderr line in text mode (LICENSE / WARNING lines keep their slice format), JSON otherwise."""
    if INSTANCE["json"]:
        obj = {
            "ts": datetime.fromtimestamp(time.time(), tz=UTC)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z"),
            "level": "info",
            "event": event,
            "instance_id": INSTANCE["id"],
            **{k: v for k, v in fields.items() if v is not None},
            "msg": line,
        }
        print(json.dumps(obj, default=str, separators=(",", ":")), file=sys.stderr, flush=True)
    else:
        print(line, file=sys.stderr, flush=True)
