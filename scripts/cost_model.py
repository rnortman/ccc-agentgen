"""Read a quota cost model (`cost-model.json`, written by quota_fit.py) and cost tokens by it.

A cost model holds, per quota window and LLM model, a coefficient for each
token category in `unit` (percent) of a `tier` seat's quota per
`per_tokens` tokens. A call's cost is the sum over categories of tokens
times coefficient over `per_tokens`. A `null` coefficient, or a model with
no entry, is not fitted: those tokens cost nothing and are returned as
uncosted. Models match by exact name.

Standard library only; Python 3.11 or newer.
"""

from __future__ import annotations

import json
import math
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from quota_dataset import CATEGORIES, default_out_file  # noqa: E402

FORMAT = 1  # the cost model's version
UNIT = "percent"
DEFAULT_WINDOW = "seven_day"  # the window a reader costs by when none is named


class CostModelError(Exception):
    """The cost-model file is missing, unreadable or not a cost model the scripts can use."""


def default_path() -> Path:
    """`cost-model.json` beside the default observations file."""
    return default_out_file().parent / "cost-model.json"


def category_tokens(counts: object) -> dict[str, int]:
    """Token counts by category from an object with one attribute per category,
    such as agent_usage.Tally or session_log.Request."""
    return {c: getattr(counts, c) for c in CATEGORIES}


def _is_number(v: object) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


@dataclass(frozen=True)
class CostWindow:
    path: Path
    created: str | None
    window: str
    unit: str
    tier: str
    per_tokens: float
    models: dict[str, dict[str, float | None]]

    def coefficient(self, model: str, category: str) -> float | None:
        """The coefficient, or None when it is `null` or the model has no entry."""
        coefs = self.models.get(model)
        return None if coefs is None else coefs.get(category)

    def cost(self, model: str, tokens: Mapping[str, int]) -> tuple[float, dict[str, int]]:
        """(cost in `unit`, uncosted tokens by category with a non-zero count)."""
        total = 0.0
        uncosted: dict[str, int] = {}
        for category in CATEGORIES:
            n = tokens.get(category) or 0
            if not n:
                continue
            k = self.coefficient(model, category)
            if k is None:
                uncosted[category] = n
            else:
                total += n * k / self.per_tokens
        return total, uncosted

    def caption(self) -> str:
        return (f"quota %: percent of a {self.tier} seat's {self.window} quota, "
                f"by the cost model created {self.created or '(unknown)'} ({self.path})")


def load(path: Path, window: str = DEFAULT_WINDOW) -> CostWindow:
    """One window of the cost model at `path`; CostModelError when it cannot be used."""
    def fail(fault: str) -> CostModelError:
        return CostModelError(f"{path}: {fault}")

    try:
        text = Path(path).read_text()
    except OSError as e:
        raise fail(f"cannot read: {e.strerror or e}") from None
    except UnicodeDecodeError as e:
        raise fail(f"cannot read: {e}") from None
    try:
        doc = json.loads(text)
    except (ValueError, RecursionError) as e:
        raise fail(f"not JSON: {e}") from None
    if not isinstance(doc, dict):
        raise fail("not a JSON object")
    if doc.get("kind") != "cost-model":
        raise fail(f"kind is {doc.get('kind')!r}, not 'cost-model'")
    if doc.get("format") != FORMAT or isinstance(doc.get("format"), bool):
        raise fail(f"format is {doc.get('format')!r}, not {FORMAT}")
    windows = doc.get("windows")
    if not isinstance(windows, dict):
        raise fail("windows is not an object")
    if window not in windows:
        have = ", ".join(sorted(windows)) or "none"
        raise fail(f"no window {window!r}; the file has: {have}")
    w = windows[window]
    if not isinstance(w, dict):
        raise fail(f"window {window!r} is not an object")
    if w.get("unit") != UNIT:
        raise fail(f"window {window!r}: unit is {w.get('unit')!r}, not {UNIT!r}")
    tier = w.get("tier")
    if not isinstance(tier, str):
        raise fail(f"window {window!r}: tier is not a string")
    per_tokens = w.get("per_tokens")
    if not (_is_number(per_tokens) and per_tokens > 0):
        raise fail(f"window {window!r}: per_tokens {per_tokens!r} is not a positive number")
    models = w.get("models")
    if not isinstance(models, dict):
        raise fail(f"window {window!r}: models is not an object")
    out: dict[str, dict[str, float | None]] = {}
    for model, coefs in models.items():
        if not isinstance(coefs, dict):
            raise fail(f"window {window!r}: model {model!r} is not an object")
        row: dict[str, float | None] = {}
        for category in CATEGORIES:
            if category not in coefs:
                raise fail(f"window {window!r}: model {model!r} has no {category}")
            k = coefs[category]
            if k is not None and not (_is_number(k) and k >= 0):
                raise fail(f"window {window!r}: model {model!r} {category} {k!r} "
                           "is not null or a number not below zero")
            row[category] = None if k is None else float(k)
        out[model] = row
    created = doc.get("created")
    return CostWindow(path=Path(path), created=created if isinstance(created, str) else None,
                      window=window, unit=UNIT, tier=tier, per_tokens=float(per_tokens), models=out)
