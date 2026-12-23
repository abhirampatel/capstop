import json
import re
from decimal import Decimal
from typing import NamedTuple

from .ledger import NANO

DATED = re.compile(r"^(.+)-(\d{8})$")


def _nano(usd) -> int:
    d = Decimal(str(usd))
    if d < 0:
        raise ValueError("negative price")
    return int(d * NANO / 1_000_000)


class Price(NamedTuple):
    input_nano: int
    output_nano: int
    long_threshold: int | None = None
    long_input_nano: int | None = None
    long_output_nano: int | None = None

    def rates(self, prompt_tokens: int) -> tuple[int, int]:
        if self.long_threshold is not None and prompt_tokens > self.long_threshold:
            return self.long_input_nano, self.long_output_nano
        return self.input_nano, self.output_nano


def normalize(p) -> Price:
    if isinstance(p, Price):
        return p
    if isinstance(p, tuple) and len(p) >= 2:
        return Price(int(p[0]), int(p[1]))
    raise TypeError(f"unusable price entry: {type(p).__name__}")


def resolve_price(prices: dict, model) -> Price | None:
    if model in prices:
        return normalize(prices[model])
    if isinstance(model, str):
        m = DATED.fullmatch(model)
        if m and m.group(1) in prices:
            return normalize(prices[m.group(1)])
    return None


def load_prices(path: str) -> dict:
    with open(path) as f:
        data = json.load(f)
    models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(models, dict) or not all(isinstance(p, dict) for p in models.values()):
        raise ValueError('expected {"models": {name: {"input_per_1m": .., "output_per_1m": ..}}}')
    out = {}
    for name, p in models.items():
        inp, outp = _nano(p["input_per_1m"]), _nano(p["output_per_1m"])
        long_prompt = p.get("long_prompt")
        if long_prompt is None:
            out[name] = Price(inp, outp)
            continue
        if not isinstance(long_prompt, dict):
            raise TypeError(f"long_prompt must be an object for {name}")
        thr = long_prompt["threshold_prompt_tokens_exclusive"]
        if type(thr) is not int or thr < 0:
            raise ValueError(f"bad long_prompt threshold for {name}")
        out[name] = Price(
            inp,
            outp,
            thr,
            _nano(long_prompt["input_per_1m"]),
            _nano(long_prompt["output_per_1m"]),
        )
    if not out:
        raise ValueError("no models")
    return out
