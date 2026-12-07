#!/usr/bin/env python3
"""Fit a cost model of quota usage per LLM model and token category.

Usage:
  scripts/quota_fit.py [--observations FILE] [--profiles FILE] [--model-out FILE]
                       [--report-out FILE] [--window KEY ...] [--bin-minutes N]
                       [--min-share F] [--bootstrap N] [--seed N]
                       [--reference MODEL]

`--observations` is `quota_dataset.py`'s output (by default
`$XDG_STATE_HOME/ccc-agentgen/quota-observations.jsonl`, else under
`~/.local/state`). `--profiles` is the profiles file (by default
`$XDG_CONFIG_HOME/ccc-agentgen/usage-profiles.toml`, else under `~/.config`):

  [tiers]              # quota size, relative to any one of them
  premium = 1.0
  standard = 0.2

  [profiles.alpha]
  tier = "premium"
  train = true         # false by default

The training profiles must share one tier; the cost model's percent is a
percent of that tier's quota. A profile with `train = false` is evaluated,
not trained on; a profile the file does not name is listed and unused.

Per window (`--window`, default `seven_day`) and profile, observations with
no flag and both readings precise are usable; consecutive usable ones are
merged into bins of at least `--bin-minutes` (default 60), a shorter
remainder joining the bin before it. A (model, category) column is fitted
when its share of the training bins' API list-price cost is at least
`--min-share` (default 0.005). The model is a least-squares fit of each
bin's rise on its tokens in the fitted columns, with no intercept and every
coefficient non-negative. Two reference fits on the same bins and columns,
one constant per LLM model and one constant overall, both in percent per
dollar of list price, are reported and never written to the cost model.
`--bootstrap N` (default 200, `--seed` 0) refits on N resamples of the
bins for 5th and 95th percentile intervals; 0 skips it. A resample whose
fit does not converge is left out of the intervals and counted in the
report; a model or reference fit that does not converge makes the window
one that cannot be fitted.

Each window's report opens with the fitted coefficients as multipliers of
a reference model's in the same category: `--reference`, by default the
fitted model with "opus" in its name that has the most list-price cost. The
reference's row shows its own resamples over its fit; every other row's
interval is of each resample's ratio to the reference in that resample.

The cost model goes to `--model-out` (default `cost-model.json` in the
state directory, `-` for none). The report goes to `--report-out` (`-` for
stdout), by default `fit-report.txt` beside the cost model, or stdout when
`--model-out` is `-`. Both are written in full to temporary files only after
every window has been fitted, then renamed into place, the report first;
they share one `created` time.

Cost model: per window, `unit` percent of a `tier` seat's quota,
`per_tokens` 1000000, and per LLM model a coefficient for each of the five
categories, `null` where the column is not fitted. A call's cost is the sum
over categories of tokens times coefficient over `per_tokens`; tokens with
a `null` coefficient, or of a model with no entry, are uncosted.

Exit 0 on success, 1 on an unreadable observations file or a window that
cannot be fitted, 2 on a usage or profiles-file error. Standard library
only; Python 3.11 or newer.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import statistics
import sys
import tempfile
import tomllib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from agent_usage import category_price  # noqa: E402
from cost_model import FORMAT, default_path  # noqa: E402
from quota_dataset import CATEGORIES, FLAGS, default_out_file  # noqa: E402
from quota_dataset import FORMAT as OBSERVATIONS_FORMAT  # noqa: E402
from session_log import format_ts, parse_utc  # noqa: E402
from usage_collect import _xdg  # noqa: E402

PER_TOKENS = 1_000_000
LEFT_OUT = (*FLAGS, "whole")  # why an observation is not usable


class FitError(Exception):
    """An input is unreadable or a window cannot be fitted; nothing is written."""


class ProfilesError(Exception):
    """The profiles file is missing or invalid."""


class NotConverged(Exception):
    """`nnls` stopped at a point that is not the non-negative least-squares optimum."""


def default_profiles() -> Path:
    return _xdg("XDG_CONFIG_HOME", ".config") / "ccc-agentgen" / "usage-profiles.toml"


@dataclass
class Profiles:
    tiers: dict[str, float]
    profiles: dict[str, tuple[str, bool]]  # name -> (tier, train)

    @property
    def training(self) -> list[str]:
        return sorted(p for p, (_, train) in self.profiles.items() if train)

    @property
    def training_tier(self) -> str:
        return self.profiles[self.training[0]][0]

    def scale(self, profile: str) -> float:
        """Training tier's quota size over the profile's."""
        return self.tiers[self.training_tier] / self.tiers[self.profiles[profile][0]]


def load_profiles(path: Path) -> Profiles:
    try:
        data = tomllib.loads(path.read_text())
    except FileNotFoundError:
        raise ProfilesError(f"profiles file not found: {path}") from None
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise ProfilesError(f"cannot read profiles file {path}: {e}") from None
    extra = set(data) - {"tiers", "profiles"}
    if extra:
        raise ProfilesError(f"{path}: unknown key {sorted(extra)[0]!r}")
    tiers = data.get("tiers")
    if not isinstance(tiers, dict) or not tiers:
        raise ProfilesError(f"{path}: no [tiers]")
    for name, size in tiers.items():
        if isinstance(size, bool) or not isinstance(size, (int, float)) or not 0 < size < math.inf:
            raise ProfilesError(f"{path}: tiers.{name} is not a positive finite number")
    tables = data.get("profiles")
    if not isinstance(tables, dict) or not tables:
        raise ProfilesError(f"{path}: no [profiles.<name>] tables")
    profiles = {}
    for name, t in tables.items():
        where = f"{path}: profiles.{name}"
        if not isinstance(t, dict):
            raise ProfilesError(f"{where} is not a table")
        extra = set(t) - {"tier", "train"}
        if extra:
            raise ProfilesError(f"{where}: unknown key {sorted(extra)[0]!r}")
        tier = t.get("tier")
        if not isinstance(tier, str):
            raise ProfilesError(f"{where}: tier is not a string")
        if tier not in tiers:
            raise ProfilesError(f"{where}: tier {tier!r} is not defined in [tiers]")
        train = t.get("train", False)
        if not isinstance(train, bool):
            raise ProfilesError(f"{where}: train is not true or false")
        profiles[name] = (tier, train)
    p = Profiles({k: float(v) for k, v in tiers.items()}, profiles)
    if not p.training:
        raise ProfilesError(f"{path}: no profile has train = true")
    train_tiers = sorted({profiles[n][0] for n in p.training})
    if len(train_tiers) > 1:
        raise ProfilesError(f"{path}: the training profiles span several tiers: {', '.join(train_tiers)}")
    return p


@dataclass
class Observation:
    profile: str
    window: str
    start: datetime
    end: datetime
    delta: float
    precise: bool
    flag: str | None
    tokens: dict[str, dict[str, int]]

    @property
    def usable(self) -> bool:
        return self.flag is None and self.precise

    @property
    def reason(self) -> str:
        """Why the observation is left out: its flag, else `whole`."""
        return self.flag or "whole"


def read_observations(path: Path) -> list[Observation]:
    try:
        fh = path.open("rb")
    except FileNotFoundError:
        raise FitError(f"observations file not found: {path}") from None
    except OSError as e:
        raise FitError(f"cannot read {path}: {e.strerror or e}") from None
    out = []
    header = False
    with fh:
        for n, raw in enumerate(fh, 1):
            if not raw.strip():
                continue
            where = f"{path}:{n}"
            try:
                rec = json.loads(raw)
            except ValueError:
                raise FitError(f"{where}: not JSON") from None
            if not isinstance(rec, dict):
                raise FitError(f"{where}: not an object")
            if not header:
                if rec.get("kind") != "dataset" or rec.get("format") != OBSERVATIONS_FORMAT:
                    raise FitError(f"{path} is not a format {OBSERVATIONS_FORMAT} observations file")
                header = True
                continue
            if rec.get("kind") != "observation":
                raise FitError(f"{where}: unknown line kind {rec.get('kind')!r}")
            out.append(_observation(rec, where))
    if not header:
        raise FitError(f"{path} is empty")
    return out


def _observation(rec: dict, where: str) -> Observation:
    start = parse_utc(rec.get("from")) if isinstance(rec.get("from"), str) else None
    end = parse_utc(rec.get("until")) if isinstance(rec.get("until"), str) else None
    delta = rec.get("delta")
    tokens = rec.get("tokens")
    ok = (isinstance(rec.get("profile"), str) and isinstance(rec.get("window"), str)
          and start is not None and end is not None
          and isinstance(delta, (int, float)) and not isinstance(delta, bool)
          and isinstance(rec.get("precise"), bool)
          and (rec.get("flag") is None or rec.get("flag") in FLAGS)
          and isinstance(tokens, dict)
          and all(isinstance(m, str) and isinstance(t, dict)
                  and all(isinstance(t.get(c), int) and not isinstance(t.get(c), bool) for c in CATEGORIES)
                  for m, t in tokens.items()))
    if not ok:
        raise FitError(f"{where}: not an observation")
    return Observation(rec["profile"], rec["window"], start, end, float(delta), rec["precise"],
                       rec["flag"], {m: {c: t[c] for c in CATEGORIES} for m, t in tokens.items()})


@dataclass
class Bin:
    profile: str
    start: datetime
    end: datetime
    rise: float = 0.0
    tokens: dict[str, dict[str, int]] = field(default_factory=dict)
    observations: int = 0

    def add(self, o: Observation) -> None:
        self.merge(Bin(o.profile, o.start, o.end, o.delta, o.tokens, 1))

    def merge(self, other: Bin) -> None:
        self.end = other.end
        self.rise += other.rise
        self.observations += other.observations
        for m, t in other.tokens.items():
            mine = self.tokens.setdefault(m, dict.fromkeys(CATEGORIES, 0))
            for c in CATEGORIES:
                mine[c] += t[c]

    @property
    def logged(self) -> bool:
        return any(any(t.values()) for t in self.tokens.values())


def segments(obs: list[Observation]) -> list[list[Observation]]:
    """Maximal runs of usable observations, each starting where the one before ended."""
    out: list[list[Observation]] = []
    run: list[Observation] = []
    for o in sorted(obs, key=lambda o: o.start):
        if not o.usable:
            if run:
                out.append(run)
            run = []
            continue
        if run and o.start != run[-1].end:
            out.append(run)
            run = []
        run.append(o)
    if run:
        out.append(run)
    return out


def bins(obs: list[Observation], minutes: float) -> list[Bin]:
    """One profile's usable observations merged into bins of at least `minutes`."""
    width = timedelta(minutes=minutes)
    out: list[Bin] = []
    for seg in segments(obs):
        made: list[Bin] = []
        cur: Bin | None = None
        for o in seg:
            if cur is None:
                cur = Bin(o.profile, o.start, o.end)
            cur.add(o)
            if cur.end - cur.start >= width:
                made.append(cur)
                cur = None
        if cur is not None:
            if made:
                made[-1].merge(cur)
            else:
                made.append(cur)
        out.extend(made)
    return out


Column = tuple[str, str]  # (model, category)


@dataclass
class Columns:
    fitted: list[Column]
    unfitted: list[tuple[Column, int, float | None]]  # column, tokens, share (None without a price)


def select_columns(train_bins: list[Bin], min_share: float) -> Columns:
    tokens: dict[Column, int] = {}
    for b in train_bins:
        for m, t in b.tokens.items():
            for c in CATEGORIES:
                if t[c]:
                    tokens[(m, c)] = tokens.get((m, c), 0) + t[c]
    cost = {col: n * category_price(*col) / PER_TOKENS
            for col, n in tokens.items() if category_price(*col) is not None}
    total = sum(cost.values())
    fitted, unfitted = [], []
    for col in sorted(tokens, key=lambda col: (col[0], CATEGORIES.index(col[1]))):
        share = cost[col] / total if col in cost and total > 0 else None
        if share is not None and share >= min_share and share > 0:
            fitted.append(col)
        else:
            unfitted.append((col, tokens[col], share))
    return Columns(fitted, unfitted)


def _solve(m: list[list[float]], v: list[float]) -> list[float] | None:
    """Gaussian elimination with partial pivoting; None when singular."""
    n = len(v)
    a = [row[:] + [v[i]] for i, row in enumerate(m)]
    for k in range(n):
        p = max(range(k, n), key=lambda i: abs(a[i][k]))
        if abs(a[p][k]) < 1e-12:
            return None
        a[k], a[p] = a[p], a[k]
        for i in range(k + 1, n):
            f = a[i][k] / a[k][k]
            if f:
                for j in range(k, n + 1):
                    a[i][j] -= f * a[k][j]
    x = [0.0] * n
    for k in reversed(range(n)):
        x[k] = (a[k][n] - sum(a[k][j] * x[j] for j in range(k + 1, n))) / a[k][k]
    return x


def nnls(rows: list[list[float]], b: list[float], max_iter: int | None = None) -> list[float]:
    """Non-negative least squares (Lawson-Hanson on the normal equations, columns scaled to unit norm).

    Raises NotConverged when it stops, at `max_iter` outer iterations (default
    3n + 10) or with columns set aside as singular, while a column held at zero
    could still lower the residual.
    """
    k = len(rows[0]) if rows else 0
    norms = [math.sqrt(sum(r[j] ** 2 for r in rows)) for j in range(k)]
    live = [j for j in range(k) if norms[j] > 0]
    a = [[r[j] / norms[j] for j in live] for r in rows]
    n = len(live)
    ata = [[sum(r[i] * r[j] for r in a) for j in range(n)] for i in range(n)]
    atb = [sum(r[i] * y for r, y in zip(a, b)) for i in range(n)]
    tol = 1e-10 * max([abs(v) for v in atb] + [1e-300])
    x = [0.0] * n
    passive: list[int] = []
    blocked: set[int] = set()

    def gradient() -> list[float]:
        return [atb[i] - sum(ata[i][j] * x[j] for j in range(n)) for i in range(n)]

    for _ in range(3 * n + 10 if max_iter is None else max_iter):
        w = gradient()
        cand = [i for i in range(n) if i not in passive and i not in blocked and w[i] > tol]
        if not cand:
            break
        passive.append(max(cand, key=lambda i: w[i]))
        while True:
            z_p = _solve([[ata[i][j] for j in passive] for i in passive], [atb[i] for i in passive])
            if z_p is None:
                blocked.add(passive.pop())
                break
            if all(z > 0 for z in z_p):
                for i, z in zip(passive, z_p):
                    x[i] = z
                break
            alpha = min(x[i] / (x[i] - z) for i, z in zip(passive, z_p) if z <= 0)
            for i, z in zip(passive, z_p):
                x[i] += alpha * (z - x[i])
            for i in passive:
                if x[i] <= tol * 1e-6:
                    x[i] = 0.0
            passive = [i for i in passive if x[i] > 0]
            if not passive:
                break
    w = gradient()
    stuck = [i for i in range(n) if i not in passive and w[i] > tol]
    if stuck:
        why = "a singular step" if any(i in blocked for i in stuck) else "the iteration limit"
        raise NotConverged(f"non-negative least squares stopped at {why} short of the optimum")
    out = [0.0] * k
    for idx, j in enumerate(live):
        out[j] = x[idx] / norms[j]
    return out


@dataclass
class Fit:
    name: str
    labels: list[str]
    coefficients: list[float]
    predicted: list[float]
    rmse: float
    r2: float | None


def fit(name: str, labels: list[str], rows: list[list[float]], y: list[float]) -> Fit:
    x = nnls(rows, y)
    pred = [sum(a * c for a, c in zip(r, x)) for r in rows]
    ssr = sum((o - p) ** 2 for o, p in zip(y, pred))
    mean = sum(y) / len(y)
    sst = sum((o - mean) ** 2 for o in y)
    return Fit(name, labels, x, pred, math.sqrt(ssr / len(y)), 1 - ssr / sst if sst > 0 else None)


def model_rows(bs: list[Bin], cols: list[Column]) -> list[list[float]]:
    """Millions of tokens per fitted column."""
    return [[b.tokens.get(m, {}).get(c, 0) / PER_TOKENS for m, c in cols] for b in bs]


def dollars(b: Bin, cols: list[Column]) -> dict[str, float]:
    """List-price cost of a bin's tokens in the fitted columns, per model."""
    out: dict[str, float] = {}
    for m, c in cols:
        n = b.tokens.get(m, {}).get(c, 0)
        out[m] = out.get(m, 0.0) + n * category_price(m, c) / PER_TOKENS
    return out


def interval(values: list[float]) -> tuple[float, float]:
    """5th and 95th percentile, interpolating linearly between order statistics."""
    if len(values) < 2:
        return values[0], values[0]
    q = statistics.quantiles(values, n=20, method="inclusive")
    return q[0], q[-1]


@dataclass
class Bootstrap:
    intervals: list[tuple[float, float]] | None  # None when no resample converged
    draws: int
    not_converged: int
    samples: list[list[float]] = field(default_factory=list)  # each converged resample's coefficients


def bootstrap(rows: list[list[float]], y: list[float], n: int, seed: int) -> Bootstrap:
    """Refit on n resamples; resamples whose fit does not converge are counted and left out."""
    rng = random.Random(seed)
    draws: list[list[float]] = []
    failed = 0
    for _ in range(n):
        idx = [rng.randrange(len(y)) for _ in y]
        try:
            draws.append(nnls([rows[i] for i in idx], [y[i] for i in idx]))
        except NotConverged:
            failed += 1
    intervals = [interval([d[j] for d in draws]) for j in range(len(rows[0]))] if draws else None
    return Bootstrap(intervals, n, failed, draws)


@dataclass
class WindowFit:
    window: str
    start: datetime
    end: datetime
    obs_counts: dict[str, dict[str, int]]
    bins: dict[str, list[Bin]]
    train_bins: list[Bin]
    columns: Columns
    model: Fit
    per_model: Fit
    proportional: Fit
    boot: Bootstrap | None

    @property
    def intervals(self) -> list[tuple[float, float]] | None:
        return None if self.boot is None else self.boot.intervals


def fit_window(window: str, obs: list[Observation], profiles: Profiles, *, bin_minutes: int,
               min_share: float, n_boot: int, seed: int) -> WindowFit:
    mine = [o for o in obs if o.window == window]
    if not mine:
        raise FitError(f"window {window}: no observations")
    counts: dict[str, dict[str, int]] = {}
    by_profile: dict[str, list[Observation]] = {}
    for o in mine:
        c = counts.setdefault(o.profile, dict.fromkeys(("usable", *LEFT_OUT), 0))
        c["usable" if o.usable else o.reason] += 1
        by_profile.setdefault(o.profile, []).append(o)
    pbins = {p: bins(os, bin_minutes) for p, os in sorted(by_profile.items()) if p in profiles.profiles}
    train_bins = [b for p in profiles.training for b in pbins.get(p, [])]
    if not train_bins:
        raise FitError(f"window {window}: no usable bins for the training profiles")
    cols = select_columns(train_bins, min_share)
    if not cols.fitted:
        raise FitError(f"window {window}: no column reaches the minimum share of list-price cost")
    y = [b.rise for b in train_bins]
    rows = model_rows(train_bins, cols.fitted)
    labels = [f"{m} {c}" for m, c in cols.fitted]
    models = sorted({m for m, _ in cols.fitted})
    cost = [dollars(b, cols.fitted) for b in train_bins]
    try:
        model = fit("model", labels, rows, y)
        per_model = fit("per-model", models, [[d.get(m, 0.0) for m in models] for d in cost], y)
        proportional = fit("proportional", ["all models"], [[sum(d.values())] for d in cost], y)
    except NotConverged as e:
        raise FitError(f"window {window}: {e}") from None
    return WindowFit(window, min(o.start for o in mine), max(o.end for o in mine), counts, pbins,
                     train_bins, cols, model, per_model, proportional,
                     bootstrap(rows, y, n_boot, seed) if n_boot > 0 else None)


def cost_model_window(wf: WindowFit, profiles: Profiles, bin_minutes: int) -> dict:
    coef = dict(zip(wf.columns.fitted, wf.model.coefficients))
    models = {}
    for m in sorted({m for m, _ in wf.columns.fitted}):
        models[m] = {c: coef.get((m, c)) for c in CATEGORIES}
    out = {"from": format_ts(min(b.start for b in wf.train_bins)),
           "until": format_ts(max(b.end for b in wf.train_bins)),
           "profiles": profiles.training, "bins": len(wf.train_bins), "bin_minutes": bin_minutes,
           "rmse": wf.model.rmse, "r2": wf.model.r2}
    if wf.intervals is not None:
        iv: dict[str, dict[str, list[float]]] = {}
        for (m, c), (lo, hi) in zip(wf.columns.fitted, wf.intervals):
            iv.setdefault(m, {})[c] = [lo, hi]
        out["intervals"] = iv
    return {"unit": "percent", "tier": profiles.training_tier, "per_tokens": PER_TOKENS,
            "models": models, "fit": out}


def _num(v: float | None, digits: int = 4) -> str:
    if v is None:
        return "-"
    if v == 0:
        return "0"
    return f"{v:.{digits}g}"


def _fit_lines(f: Fit, wf: WindowFit) -> list[str]:
    lines = [f"  fit {f.name}: {len(f.coefficients)} parameters, rmse {_num(f.rmse)} points, "
             f"r2 {_num(f.r2)}"]
    totals: dict[str, list[float]] = {}
    for b, p in zip(wf.train_bins, f.predicted):
        t = totals.setdefault(b.profile, [0.0, 0.0])
        t[0] += b.rise
        t[1] += p
    for prof, (obs, pred) in totals.items():
        lines.append(f"    {prof}: observed rise {obs:.1f}, predicted {pred:.1f}")
    if f.name != "model":
        for label, c in zip(f.labels, f.coefficients):
            lines.append(f"    constant {label}: {_num(c)} percent per dollar of list price")
    return lines


def default_reference(wf: WindowFit) -> str | None:
    """The fitted opus model with the most list-price cost in the training bins, or None."""
    cost: dict[str, float] = {}
    for b in wf.train_bins:
        for m, d in dollars(b, wf.columns.fitted).items():
            if "opus" in m:
                cost[m] = cost.get(m, 0.0) + d
    return max(sorted(cost), key=lambda m: cost[m]) if cost else None


def _mult(v: float) -> str:
    return f"{v:.2f}"


def multiplier_lines(wf: WindowFit, reference: str | None) -> list[str]:
    """Each fitted model's coefficient per category as a multiple of the reference model's."""
    if reference is None:
        return ["multipliers: no reference model (no fitted opus model; name one with --reference)"]
    fitted = wf.columns.fitted
    if not any(m == reference for m, _ in fitted):
        return [f"multipliers: reference {reference} has no fitted column in this window"]
    idx = {col: i for i, col in enumerate(fitted)}
    coef = wf.model.coefficients
    samples = wf.boot.samples if wf.boot is not None else []
    ref_k = {c: coef[idx[(reference, c)]] for c in CATEGORIES if (reference, c) in idx}
    lines = [f"multipliers vs {reference} (= 1x), per token category"
             + (" [5th, 95th percentile]" if samples else "") + ":"]
    if samples:
        lines.append(f"  the {reference} row's interval is its own coefficient's resamples over its fit; "
                     f"other rows' are each resample's ratio to {reference} in that resample")
    lines.append("  - : not fitted for that model or for the reference, or the reference coefficient is 0")
    zero_draws = 0
    table = [["1x =", *[_num(ref_k[c]) if c in ref_k else "-" for c in CATEGORIES]]]
    models = sorted({m for m, _ in fitted}, key=lambda m: (m != reference, m))
    for m in models:
        row = [m]
        for c in CATEGORIES:
            r = ref_k.get(c)
            if (m, c) not in idx or not r:
                row.append("-")
                continue
            j, k = idx[(m, c)], idx[(reference, c)]
            cell = _mult(coef[j] / r) + "x"
            if samples:
                if m == reference:
                    ratios = [d[j] / r for d in samples]
                else:
                    ratios = [d[j] / d[k] for d in samples if d[k] > 0]
                    zero_draws = max(zero_draws, len(samples) - len(ratios))
                if ratios:
                    lo, hi = interval(ratios)
                    cell += f" [{_mult(lo)}, {_mult(hi)}]"
            row.append(cell)
        table.append(row)
    head = ["model", *CATEGORIES]
    widths = [max(len(r[i]) for r in [head, *table]) for i in range(len(head))]
    for r in [head, *table]:
        lines.append("  " + "  ".join(v.ljust(w) for v, w in zip(r, widths)).rstrip())
    lines.append("  1x = is the reference's coefficient, percent of the quota per million tokens")
    if zero_draws:
        lines.append(f"  up to {zero_draws} resamples with a zero {reference} coefficient are left out "
                     "of a ratio's interval")
    return lines


def report_window(wf: WindowFit, profiles: Profiles, reference: str | None = None) -> list[str]:
    lines = [f"== window {wf.window} ==",
             f"observations: {format_ts(wf.start)} .. {format_ts(wf.end)}"]
    lines += multiplier_lines(wf, reference or default_reference(wf))
    lines.append(f"per profile: usable / left out ({', '.join(LEFT_OUT)}) / bins / rise in bins")
    for prof, c in sorted(wf.obs_counts.items()):
        role = ("train" if profiles.profiles[prof][1] else "held out") if prof in profiles.profiles \
            else "not in profiles file"
        bs = wf.bins.get(prof, [])
        lines.append(f"  {prof} ({role}): {c['usable']} / {', '.join(str(c[r]) for r in LEFT_OUT)} / "
                     f"{len(bs)} / {sum(b.rise for b in bs):.1f}")
    lines.append(f"training: {len(wf.train_bins)} bins of {', '.join(profiles.training)}, "
                 f"rise {sum(b.rise for b in wf.train_bins):.1f}")
    if wf.columns.unfitted:
        lines.append("unfitted columns (tokens, share of list-price cost):")
        for (m, c), n, share in wf.columns.unfitted:
            lines.append(f"  {m} {c}: {n}, " + ("no list price" if share is None else f"{share:.4%}"))
    else:
        lines.append("unfitted columns: none")
    lines += _fit_lines(wf.model, wf)
    if wf.boot is not None:
        lines.append(f"    bootstrap: {wf.boot.draws} resamples, {wf.boot.not_converged} did not converge "
                     "and are left out of the intervals"
                     + ("" if wf.boot.intervals is not None else "; no intervals"))
    lines.append("    coefficients: percent per million tokens [5th, 95th percentile]; "
                 "percent per dollar of list price")
    for i, ((m, c), coef) in enumerate(zip(wf.columns.fitted, wf.model.coefficients)):
        iv = "" if wf.intervals is None else f" [{_num(wf.intervals[i][0])}, {_num(wf.intervals[i][1])}]"
        lines.append(f"    {m} {c}: {_num(coef)}{iv}; {_num(coef / category_price(m, c))}")
    lines += _fit_lines(wf.per_model, wf)
    lines += _fit_lines(wf.proportional, wf)
    unseen = [(p, [b for b in bs if b.rise > 0 and not b.logged]) for p, bs in wf.bins.items()]
    unseen = [(p, bs) for p, bs in unseen if bs]
    lines.append("bins with a rise and no logged tokens:" + ("" if unseen else " none"))
    for p, bs in unseen:
        lines.append(f"  {p}: {len(bs)} bins, rise {sum(b.rise for b in bs):.1f}")
    coef = dict(zip(wf.columns.fitted, wf.model.coefficients))
    for prof in sorted(p for p in wf.obs_counts if p in profiles.profiles and not profiles.profiles[p][1]):
        scale = profiles.scale(prof)
        bs = wf.bins.get(prof, [])
        head = f"held out {prof} (tier {profiles.profiles[prof][0]}, model x {_num(scale)})"
        if not bs:
            lines.append(f"{head}: no usable bins")
            continue
        pred = [scale * sum(b.tokens.get(m, {}).get(c, 0) / PER_TOKENS * k for (m, c), k in coef.items())
                for b in bs]
        obs = sum(b.rise for b in bs)
        rmse = math.sqrt(sum((b.rise - p) ** 2 for b, p in zip(bs, pred)) / len(bs))
        lines.append(f"{head}: {len(bs)} bins, observed rise {obs:.1f}, predicted {sum(pred):.1f}, "
                     f"difference {obs - sum(pred):.1f}, rmse {_num(rmse)} points")
        lines.append(f"  {_uncosted(bs, coef)}")
    return lines


def _uncosted(bs: list[Bin], coef: dict[Column, float]) -> str:
    """The bins' tokens the cost model has no coefficient for, and their share of list-price cost."""
    tokens = unpriced = 0
    cost = uncosted_cost = 0.0
    for b in bs:
        for m, t in b.tokens.items():
            for c in CATEGORIES:
                price = category_price(m, c)
                if price is None:
                    unpriced += t[c]
                else:
                    cost += t[c] * price
                if (m, c) not in coef:
                    tokens += t[c]
                    if price is not None:
                        uncosted_cost += t[c] * price
    share = f"{uncosted_cost / cost:.4%}" if cost > 0 else "-"
    return (f"uncosted tokens {tokens}, {share} of list-price cost"
            + (f", {unpriced} of them without a list price" if unpriced else ""))


def report(created: str, options: list[str], model_path: Path | None, profiles: Profiles,
           fits: list[WindowFit], unknown: list[str], reference: str | None = None) -> str:
    lines = [f"created: {created}", *options,
             f"cost model: {model_path if model_path is not None else 'not written'}",
             f"training tier: {profiles.training_tier}",
             "profiles not in the profiles file: " + (", ".join(unknown) or "none")]
    for wf in fits:
        lines.append("")
        lines += report_window(wf, profiles, reference)
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="quota_fit.py", description=__doc__.split("\n")[0])
    ap.add_argument("--observations", type=Path, help="quota_dataset.py's output")
    ap.add_argument("--profiles", type=Path, help="the profiles file")
    ap.add_argument("--model-out", help="cost model file, '-' for none")
    ap.add_argument("--report-out", help="fit report file, '-' for stdout")
    ap.add_argument("--window", action="extend", nargs="+", metavar="KEY", help="windows to fit")
    ap.add_argument("--bin-minutes", type=int, default=60)
    ap.add_argument("--min-share", type=float, default=0.005)
    ap.add_argument("--bootstrap", type=int, default=200)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--reference", metavar="MODEL", help="the model the report's multipliers are relative to")
    args = ap.parse_args(argv)
    if not args.bin_minutes > 0:
        ap.error("--bin-minutes must be positive")
    if not 0 <= args.min_share <= 1:
        ap.error("--min-share must be between 0 and 1")
    if args.bootstrap < 0:
        ap.error("--bootstrap must not be negative")
    windows = list(dict.fromkeys(args.window or ["seven_day"]))
    obs_path = args.observations or default_out_file()
    prof_path = args.profiles or default_profiles()
    try:
        profiles = load_profiles(prof_path)
    except ProfilesError as e:
        sys.stderr.write(f"quota_fit.py: {e}\n")
        return 2
    model_path = None if args.model_out == "-" else Path(args.model_out) if args.model_out else default_path()
    if args.report_out == "-":
        report_path = None
    elif args.report_out:
        report_path = Path(args.report_out)
    else:
        report_path = None if model_path is None else model_path.parent / "fit-report.txt"
    try:
        obs = read_observations(obs_path)
        fits = [fit_window(w, obs, profiles, bin_minutes=args.bin_minutes, min_share=args.min_share,
                           n_boot=args.bootstrap, seed=args.seed) for w in windows]
    except FitError as e:
        sys.stderr.write(f"quota_fit.py: {e}\n")
        return 1
    created = format_ts(datetime.now(timezone.utc))
    unknown = sorted({o.profile for o in obs if o.window in windows} - set(profiles.profiles))
    options = [f"options: window {' '.join(windows)}; bin-minutes {args.bin_minutes}; "
               f"min-share {args.min_share}; bootstrap {args.bootstrap}; seed {args.seed}",
               f"observations: {obs_path}", f"profiles: {prof_path}"]
    text = report(created, options, model_path, profiles, fits, unknown, args.reference)
    model = {"kind": "cost-model", "format": FORMAT, "created": created,
             "windows": {wf.window: cost_model_window(wf, profiles, args.bin_minutes) for wf in fits}}
    files = [(p, t) for p, t in [(report_path, text), (model_path, json.dumps(model, indent=1) + "\n")]
             if p is not None]
    staged: list[tuple[Path, Path]] = []
    try:
        for path, content in files:
            try:
                staged.append((_stage(path, content), path))
            except OSError as e:
                sys.stderr.write(f"quota_fit.py: cannot write {path}: {e}; nothing was replaced\n")
                return 1
        if report_path is None:
            sys.stdout.write(text)
            sys.stdout.flush()
        done: list[Path] = []
        for tmp, path in staged:
            try:
                os.replace(tmp, path)
            except OSError as e:
                already = f"; {', '.join(map(str, done))} already replaced" if done else "; nothing was replaced"
                sys.stderr.write(f"quota_fit.py: cannot write {path}: {e}{already}\n")
                return 1
            done.append(path)
            sys.stderr.write(f"quota_fit.py: wrote {path}\n")
    finally:
        for tmp, _ in staged:
            tmp.unlink(missing_ok=True)
    return 0


def _stage(path: Path, content: str) -> Path:
    """`content` in a temporary file in `path`'s directory, for a rename over `path`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return Path(tmp)


if __name__ == "__main__":
    sys.exit(main())
