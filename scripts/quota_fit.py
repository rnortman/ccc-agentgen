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
coefficient non-negative; it ignores the entrypoint and is reported for
comparison, not written to the cost model (see below). Two reference fits on the same bins and columns,
one constant per LLM model and one constant overall, both in percent per
dollar of list price, are reported and never written to the cost model.
`--bootstrap N` (default 200, `--seed` 0) refits on N resamples of the
bins for 5th and 95th percentile intervals; 0 skips it. A resample whose
fit does not converge is left out of the intervals and counted in the
report; a model or reference fit that does not converge makes the window
one that cannot be fitted.

The observations' tokens are per entrypoint group (`sdk-cli`, `cli`,
`other`; see quota_dataset.py). The model and both reference fits use the
tokens summed over the groups. Three more fits give the groups a part:

- `group multiplier`: shared (model, category) coefficients, which price
  `other` tokens, times one multiplier for `sdk-cli` and one for `cli`, so
  two more parameters. Every multiplier is relative to `other` (`ccc`,
  `brenn`: the labels one-shot work runs under from now on), whatever
  groups the data holds. **The cost model is written from this fit**: its
  shared coefficients. All bins inform them, including those from before
  any `other` traffic, through the other groups' multipliers;
- `group x category multiplier`: the same with one multiplier per (group,
  category);
- `full split`: separate (model, category) columns per group, each group's
  columns chosen by `--min-share` of that group's own list-price cost; the
  columns that miss it are listed.

The last two are reported only, never written to the cost model.

The two multiplier fits are bilinear; they are solved by Gauss-Newton, each
step one non-negative least-squares fit in coefficients and multipliers
together, the step halved until the sum of squares falls. A multiplier
whose group has no tokens in its columns with a nonzero coefficient is not
identified, and one whose category has no `other` tokens is held at 1 (the
shared coefficients there pool the other groups and price no `other`
tokens); both print `-` and are not counted as parameters. Where `other`'s
best price for a key is 0 while another group's is not, the optimum is
shared coefficients 0 and multipliers +inf, which the `other`-anchored
solve cannot reach; when that solve does not settle, the fit is solved
anchored at `sdk-cli` (then `cli`), where the point is `other`'s
multiplier at 0, and converted back with the same predictions. The report
says where this happened ("`other` price for <key> -> 0"), prints those
multipliers as `inf` and counts them at +inf in the intervals, so an
interval's upper end can read `inf`. Only a resample (or CV fold) that no
anchor solves is counted as not converged. Bootstrap intervals use
the same resamples as the model's; the multipliers also get a block
bootstrap that resamples whole (profile, UTC day) blocks of bins, since
neighbouring bins are correlated. A resample in which a multiplier is not
identified, or in which a full-split column has no tokens, is left out of
that interval, and the report counts such resamples per multiplier or
column. Each full-split column shows how many training bins have tokens
in it, flagged when fewer than its group has columns.
The window then compares all six fits out of sample: each (profile, UTC
day) block of training bins is left out in turn and predicted from the
same fit on the other bins, with the columns chosen on all of them; the
report gives each fit's parameters, in-sample r2 and rmse, CV SSR, rmse and
r2, and each `train = false` profile's observed less predicted rise and
rmse under the fit on all training bins.

The report's header names the fit the cost model is written from. Each
window opens with two tables that together give what everything costs.
The first is the cost model's coefficients as multipliers of a reference
model's in the same category: `--reference`, by default the fitted model
with "opus" in its name that has the most list-price cost. The
reference's row shows its own resamples over its fit; every other row's
interval is of each resample's ratio to the reference in that resample
(bin bootstrap). The second gives each entrypoint group's multiplier
relative to `other` (= 1x), with the 5th-95th percentile of each block
bootstrap resample's ratio.

The cost model goes to `--model-out` (default `cost-model.json` in the
state directory, `-` for none). The report goes to `--report-out` (`-` for
stdout), by default `fit-report.txt` beside the cost model, or stdout when
`--model-out` is `-`. Both are written in full to temporary files only after
every window has been fitted, then renamed into place, the report first;
they share one `created` time.

Cost model: per window, `unit` percent of a `tier` seat's quota,
`per_tokens` 1000000, and per LLM model a coefficient for each of the five
categories, `null` where the column is not fitted or the training bins have
no `other` tokens (then every coefficient: nothing prices `other` tokens,
and the report says so). A call's cost is the
sum over categories of tokens times coefficient over `per_tokens`; tokens
with a `null` coefficient, or of a model with no entry, are uncosted. The
coefficients price `other`-entrypoint tokens whatever entrypoint the call
had. `fit` records the fit's bins, rmse, r2, bin-bootstrap `intervals`,
and `form` ("group multiplier") and `entrypoint_group` ("other").

Exit 0 on success, 1 on an unreadable observations file (including one of
another format: re-run quota_dataset.py) or a window that cannot be fitted
(including a group multiplier fit that does not converge; the other two
group fits are reported when they do not converge, not an error), 2 on a
usage or profiles-file error. Standard library only; Python 3.11 or newer.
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
from quota_dataset import CATEGORIES, FLAGS, GROUPS, default_out_file  # noqa: E402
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
    tokens: dict[str, dict[str, int]]  # model -> category -> tokens, summed over the groups
    groups: dict[str, dict[str, dict[str, int]]] = field(default_factory=dict)  # group -> model -> ...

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


def _model_tokens(t) -> bool:
    return isinstance(t, dict) and all(
        isinstance(m, str) and isinstance(cs, dict)
        and all(isinstance(cs.get(c), int) and not isinstance(cs.get(c), bool) for c in CATEGORIES)
        for m, cs in t.items())


def sum_groups(groups: dict[str, dict[str, dict[str, int]]]) -> dict[str, dict[str, int]]:
    """Tokens per model and category, summed over the entrypoint groups."""
    out: dict[str, dict[str, int]] = {}
    for t in groups.values():
        for m, cs in t.items():
            mine = out.setdefault(m, dict.fromkeys(CATEGORIES, 0))
            for c in CATEGORIES:
                mine[c] += cs[c]
    return {m: out[m] for m in sorted(out)}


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
          and all(g in GROUPS and _model_tokens(t) for g, t in tokens.items()))
    if not ok:
        raise FitError(f"{where}: not an observation")
    groups = {g: {m: {c: cs[c] for c in CATEGORIES} for m, cs in t.items()} for g, t in tokens.items()}
    return Observation(rec["profile"], rec["window"], start, end, float(delta), rec["precise"],
                       rec["flag"], sum_groups(groups), groups)


@dataclass
class Bin:
    profile: str
    start: datetime
    end: datetime
    rise: float = 0.0
    tokens: dict[str, dict[str, int]] = field(default_factory=dict)
    observations: int = 0
    groups: dict[str, dict[str, dict[str, int]]] = field(default_factory=dict)

    def add(self, o: Observation) -> None:
        self.merge(Bin(o.profile, o.start, o.end, o.delta, o.tokens, 1, o.groups))

    def merge(self, other: Bin) -> None:
        self.end = other.end
        self.rise += other.rise
        self.observations += other.observations
        _add_tokens(self.tokens, other.tokens)
        for g, t in other.groups.items():
            _add_tokens(self.groups.setdefault(g, {}), t)

    @property
    def logged(self) -> bool:
        return any(any(t.values()) for t in self.tokens.values())


def _add_tokens(into: dict[str, dict[str, int]], add: dict[str, dict[str, int]]) -> None:
    for m, t in add.items():
        mine = into.setdefault(m, dict.fromkeys(CATEGORIES, 0))
        for c in CATEGORIES:
            mine[c] += t[c]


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
    return _select([b.tokens for b in train_bins], min_share)


def _select(token_sets: list[dict[str, dict[str, int]]], min_share: float) -> Columns:
    """The (model, category) columns whose share of the sets' list-price cost reaches `min_share`."""
    tokens: dict[Column, int] = {}
    for ts in token_sets:
        for m, t in ts.items():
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
    x = _nnls_scaled(ata, atb, max_iter)
    out = [0.0] * k
    for idx, j in enumerate(live):
        out[j] = x[idx] / norms[j]
    return out


def nnls_gram(ata: list[list[float]], atb: list[float], max_iter: int | None = None) -> list[float]:
    """`nnls` from the normal equations A'A and A'b; a column with a zero diagonal gets 0."""
    k = len(atb)
    norms = [math.sqrt(ata[j][j]) if ata[j][j] > 0 else 0.0 for j in range(k)]
    live = [j for j in range(k) if norms[j] > 0]
    x = _nnls_scaled([[ata[i][j] / (norms[i] * norms[j]) for j in live] for i in live],
                     [atb[i] / norms[i] for i in live], max_iter)
    out = [0.0] * k
    for idx, j in enumerate(live):
        out[j] = x[idx] / norms[j]
    return out


def _nnls_scaled(ata: list[list[float]], atb: list[float], max_iter: int | None) -> list[float]:
    """Lawson-Hanson on normal equations whose columns have unit norm."""
    n = len(atb)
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
    return x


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
    """5th and 95th percentile, interpolating linearly between order statistics; a +inf value
    (an unbounded multiplier) sorts last, and a percentile that reaches it is +inf."""
    if len(values) < 2:
        return values[0], values[0]
    big = 1e300  # stands in for +inf, which the interpolation would turn into nan
    q = statistics.quantiles([big if v == math.inf else v for v in values], n=20, method="inclusive")
    return tuple(math.inf if v >= big * 1e-10 else v for v in (q[0], q[-1]))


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
    groups: GroupFits | None = None

    @property
    def intervals(self) -> list[tuple[float, float]] | None:
        return None if self.boot is None else self.boot.intervals

    @property
    def cost_fit(self) -> GroupFit:
        return next(gf for gf in self.groups.fits if gf.design.name == COST_FIT)

    def cost_coefficients(self, sol: Solution | None = None) -> list[float | None]:
        """Each fitted column's coefficient for COST_GROUP (= BASE) tokens under the cost fit (or one
        of its resamples): the shared coefficient; None where the fit has no COST_GROUP tokens, since
        the shared coefficient there would pool the other groups' tokens."""
        gf = self.cost_fit
        sol = sol or gf.solution
        return [None if gf.design.key(j) in sol.unanchored else sol.params[j]
                for j in range(len(gf.design.cols))]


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
    wf = WindowFit(window, min(o.start for o in mine), max(o.end for o in mine), counts, pbins,
                   train_bins, cols, model, per_model, proportional,
                   bootstrap(rows, y, n_boot, seed) if n_boot > 0 else None,
                   fit_groups(pbins, train_bins, cols, profiles, [model, per_model, proportional],
                              min_share=min_share, n_boot=n_boot, seed=seed))
    if wf.cost_fit.solution is None:
        raise FitError(f"window {window}: the {COST_FIT} fit, which the cost model is written from, "
                       f"did not converge: {wf.cost_fit.error}")
    return wf


# --- entrypoint-group fits -------------------------------------------------
#
# Every fit below, and the three above when cross-validated, is a least-squares fit on a bin's
# tokens per (group, model, category) column, so each is solved from the moments Z'Z, Z'y of
# those columns. Moments add over bins, which makes resampling and leaving blocks out cheap.

GColumn = tuple[str, str, str]  # (entrypoint group, model, category)
COST_FIT = "group multiplier"  # the fit the cost model is written from ...
COST_GROUP = "other"  # ... priced for this group's tokens: ccc, brenn and other set labels
BASE = COST_GROUP  # the group every multiplier is relative to; its tokens are priced by the shared coefficients
OTHERS = tuple(g for g in GROUPS if g != BASE)  # the groups with multipliers
Row = list[tuple[int, float]]  # a bin's nonzero group columns: (index, millions of tokens)
GN_MAX_ITER = 200
GN_REL, GN_ABS = 1e-10, 1e-13  # settled: a step promises less than this share of the SSR (or of y'y)
MULT_BOUND = 1e6  # a multiplier above this is BASE's price at 0 reached to rounding: +inf


@dataclass
class Moments:
    """Z'Z, Z'y, y'y, the weight and the weighted sum of y, over some bins."""
    gram: list[list[float]]
    zy: list[float]
    yy: float = 0.0
    n: float = 0.0
    ysum: float = 0.0

    @classmethod
    def zero(cls, k: int) -> Moments:
        return cls([[0.0] * k for _ in range(k)], [0.0] * k)

    def add_row(self, row: Row, y: float, w: float = 1.0) -> None:
        for i, a in row:
            wa = w * a
            self.zy[i] += wa * y
            g = self.gram[i]
            for j, b in row:
                g[j] += wa * b
        self.yy += w * y * y
        self.n += w
        self.ysum += w * y

    def add(self, other: Moments, w: float = 1.0) -> None:
        for gi, oi in zip(self.gram, other.gram):
            for j, v in enumerate(oi):
                if v:
                    gi[j] += w * v
        for j, v in enumerate(other.zy):
            self.zy[j] += w * v
        self.yy += w * other.yy
        self.n += w * other.n
        self.ysum += w * other.ysum


def moments(rows: list[Row], y: list[float], k: int, weights: list[float] | None = None) -> Moments:
    mo = Moments.zero(k)
    for i, (row, v) in enumerate(zip(rows, y)):
        w = 1.0 if weights is None else weights[i]
        if w:
            mo.add_row(row, v, w)
    return mo


def group_rows(bs: list[Bin], zcols: list[GColumn]) -> list[Row]:
    """Millions of tokens per group column; tokens of no group column are left out."""
    idx = {col: i for i, col in enumerate(zcols)}
    out = []
    for b in bs:
        row = []
        for g, t in b.groups.items():
            for m, cs in t.items():
                for c in CATEGORIES:
                    i = idx.get((g, m, c))
                    if i is not None and cs[c]:
                        row.append((i, cs[c] / PER_TOKENS))
        out.append(sorted(row))
    return out


def predict(row: Row, beta: list[float]) -> float:
    return sum(a * beta[i] for i, a in row)


@dataclass
class Solution:
    beta: list[float]  # coefficient on each group column
    params: list[float]  # the design's own parameters (for a ScaledDesign, the base coefficients)
    multipliers: dict[tuple[str, str], float | None] = field(default_factory=dict)  # None: not identified
    iterations: int = 0
    absent: set[int] = field(default_factory=set)  # params with no tokens in these bins, fitted as 0
    unanchored: set[str] = field(default_factory=set)  # multiplier keys with no BASE tokens: the shared
    # coefficients there pool the other groups' tokens and do not price BASE tokens
    diverged: set[str] = field(default_factory=set)  # keys where BASE's best price is 0: its shared
    # coefficients are 0 and the other groups' multipliers there are +inf (see ScaledDesign)
    anchor: str = BASE  # the group `multipliers` are relative to

    @property
    def n_params(self) -> int:
        return len(self.params) + sum(v is not None for v in self.multipliers.values())


@dataclass
class LinearDesign:
    """Parameters that each weigh a fixed combination of group columns: `terms[p]` = [(index, weight)]."""
    name: str
    labels: list[str]
    terms: list[list[tuple[int, float]]]
    k: int

    def solve(self, mo: Moments, start: Solution | None = None) -> Solution:
        g = mo.gram
        ata = [[sum(a * b * g[i][j] for i, a in tp for j, b in tq) for tq in self.terms] for tp in self.terms]
        atb = [sum(a * mo.zy[i] for i, a in tp) for tp in self.terms]
        sol = self.solution(nnls_gram(ata, atb))
        sol.absent = {p for p in range(len(self.terms)) if not ata[p][p] > 0}
        return sol

    def solution(self, x: list[float]) -> Solution:
        beta = [0.0] * self.k
        for xp, tp in zip(x, self.terms):
            for i, a in tp:
                beta[i] += a * xp
        return Solution(beta, list(x))


@dataclass
class ScaledDesign:
    """Shared (model, category) coefficients, times a multiplier per (group, key), BASE fixed at 1.

    `key` maps a category to its multiplier's key: one key for all ("all") or the category
    itself. A key with no BASE tokens has its multipliers held at 1 (reported as not determined),
    since nothing anchors them, and its shared coefficients then price no BASE tokens;
    a multiplier whose group has no tokens in the key's fitted columns is not identified.
    Solved by Gauss-Newton: linearised at the current point, the fit is linear in coefficients
    and multipliers together and is solved as one non-negative least squares; the step is
    halved until the sum of squares falls, and iteration stops when the full step's linearised
    model promises a decrease below GN_REL of the sum of squares (or GN_ABS of y'y). A step that
    promises more but that no halving makes lower is NotConverged. The coefficients are then refitted for the
    final multipliers.
    """
    name: str
    cols: list[Column]
    keys: list[str]
    per_category: bool
    z: dict[tuple[str, int], int]  # (group, base column index) -> group column index
    k: int
    anchor: str = BASE  # the group the multipliers are solved relative to; see solve

    def key(self, j: int) -> str:
        return self.cols[j][1] if self.per_category else "all"

    def solve(self, mo: Moments, start: Solution | None = None) -> Solution:
        """The fit with multipliers relative to BASE.

        Where BASE's best price for a key is 0 while another group's is not, that optimum lies at
        shared coefficients 0 and multipliers +inf, which Gauss-Newton anchored at BASE walks
        toward without reaching. So when the BASE-anchored solve does not settle, the fit is solved
        anchored at each other group in turn, where that point is BASE's multiplier at 0, and the
        first that settles with BASE's multiplier determined wherever BASE has tokens (an anchor
        with no tokens there settles vacuously and is passed over) is converted back: BASE's multiplier 0 becomes `diverged` (shared
        coefficients 0, other multipliers +inf), any other key is divided through. A multiplier
        above MULT_BOUND in a settled solve is the same point reached to rounding and is treated
        alike. NotConverged only when no anchor settles."""
        try:
            return self._bounded(self._solve(mo, start))
        except NotConverged as e:
            first = e
        has_base = {key: any(mo.gram[i][i] > 0 for i in (self.z[(BASE, j)] for j in range(len(self.cols))
                                                          if self.key(j) == key)) for key in self.keys}
        for alt in OTHERS:
            d = ScaledDesign(self.name, self.cols, self.keys, self.per_category, self.z, self.k, alt)
            try:
                sol = d._solve(mo, None)
            except NotConverged:
                continue
            # an anchor with no tokens where BASE has some settles vacuously (its multipliers held at
            # 1, BASE's undetermined): it has not solved that key, so try the next
            if any(has_base[key] and sol.multipliers.get((BASE, key)) is None for key in self.keys):
                continue
            return self._bounded(self._from_anchor(sol, has_base))
        raise first

    def _bounded(self, sol: Solution) -> Solution:
        """A key whose multiplier passed MULT_BOUND has reached BASE's zero price to rounding (an
        exact fit can get there before the multiplier runs off): mark it diverged, its multipliers
        above the bound +inf and the others there (0 times 0) not determined, its shared
        coefficients 0. Predictions are unchanged."""
        hit = {key for (g, key), v in sol.multipliers.items() if v is not None and v > MULT_BOUND}
        if not hit:
            return sol
        mult = {f: (v if f[1] not in hit else math.inf if v is not None and v > MULT_BOUND else None)
                for f, v in sol.multipliers.items()}
        params = [0.0 if self.key(j) in hit else x for j, x in enumerate(sol.params)]
        return Solution(sol.beta, params, mult, sol.iterations, unanchored=sol.unanchored,
                        diverged=sol.diverged | hit, anchor=sol.anchor)

    def _from_anchor(self, sol: Solution, has_base: dict[str, bool]) -> Solution:
        """A solution anchored at another group, re-expressed relative to BASE (same predictions).
        A key is unanchored only where BASE has no tokens (`has_base`); the caller has checked that
        BASE's multiplier is determined everywhere else."""
        J = len(self.cols)
        mult: dict[tuple[str, str], float | None] = {}
        params = [0.0] * J
        diverged = set()
        unanchored = {key for key in self.keys if not has_base[key]}
        for key in self.keys:
            base = None if key in unanchored else sol.multipliers.get((BASE, key))
            if base == 0:
                diverged.add(key)
            for g in OTHERS:
                v = 1.0 if g == sol.anchor else sol.multipliers.get((g, key))
                if base is None or v is None or (base == 0 and v == 0):
                    mult[(g, key)] = None
                else:
                    mult[(g, key)] = math.inf if base == 0 else v / base
        for j in range(J):
            base = None if self.key(j) in unanchored else sol.multipliers.get((BASE, self.key(j)))
            params[j] = sol.params[j] * (base or 0.0)
        return Solution(sol.beta, params, mult, sol.iterations, unanchored=unanchored, diverged=diverged)

    def _solve(self, mo: Moments, start: Solution | None = None) -> Solution:
        J, nG, gram, zy = len(self.cols), len(GROUPS), mo.gram, mo.zy
        order = (self.anchor, *[g for g in GROUPS if g != self.anchor])  # index 0 is the anchor
        zi = [[self.z[(g, j)] for j in range(J)] for g in order]
        blocks = [[[[gram[zi[a][i]][zi[b][j]] for j in range(J)] for i in range(J)] for b in range(nG)]
                  for a in range(nG)]
        zyg = [[zy[zi[a][j]] for j in range(J)] for a in range(nG)]
        keyof = [self.key(j) for j in range(J)]
        members = {key: [j for j in range(J) if keyof[j] == key] for key in self.keys}
        has = [{key: any(blocks[a][a][j][j] > 0 for j in members[key]) for key in self.keys} for a in range(nG)]
        free = [(a, key) for a in range(1, nG) for key in self.keys if has[0][key] and has[a][key]]
        mult = {(a, key): 1.0 for a in range(1, nG) for key in self.keys}
        if start is not None and start.anchor == self.anchor:
            mult.update({(order.index(g), key): v for (g, key), v in start.multipliers.items()
                         if (order.index(g), key) in free and v is not None and v != math.inf})
        identified = dict.fromkeys(free, True)

        def scales(m: dict) -> list[list[float]]:
            return [[1.0] * J] + [[m[(a, keyof[j])] for j in range(J)] for a in range(1, nG)]

        def k_step(sc: list[list[float]]) -> list[float]:
            ata = [[0.0] * J for _ in range(J)]
            for a in range(nG):
                for b in range(nG):
                    sb = sc[b]
                    for i in range(J):
                        sai = sc[a][i]
                        if sai:
                            row, bi = ata[i], blocks[a][b][i]
                            for j in range(J):
                                row[j] += sai * sb[j] * bi[j]
            return nnls_gram(ata, [sum(sc[a][i] * zyg[a][i] for a in range(nG)) for i in range(J)])

        def ssr(sc: list[list[float]], coef: list[float]) -> float:
            return ssr_beta([[sc[a][j] * coef[j] for j in range(J)] for a in range(nG)])

        def ssr_beta(beta: list[list[float]]) -> float:
            q = sum(beta[a][i] * sum(bj * x for bj, x in zip(beta[b], blocks[a][b][i]))
                    for a in range(nG) for b in range(nG) for i in range(J) if beta[a][i])
            return mo.yy - 2 * sum(beta[a][j] * zyg[a][j] for a in range(nG) for j in range(J)) + q

        def gn_step(coef: list[float]) -> tuple[list[float], dict]:
            """Linearise at (coef, mult) and solve for both at once: an NNLS in (coef, mult)."""
            sc = scales(mult)
            # a multiplier moves the fit only through columns where its group has tokens and the
            # coefficient is not 0; with none, it is not identified
            mcols = [(f, [(f[0], j, coef[j]) for j in members[f[1]] if coef[j] and blocks[f[0]][f[0]][j][j] > 0])
                     for f in free]
            for f, t in mcols:
                identified[f] = bool(t)
            mcols = [(f, t) for f, t in mcols if t]
            terms = [[(a, j, sc[a][j]) for a in range(nG)] for j in range(J)] + [t for _, t in mcols]
            # target y + sum_f mult_f u_f, as moments: Z'y + Z'Z w
            w = [[0.0] * J for _ in range(nG)]
            for f, t in mcols:
                for a, j, x in t:
                    w[a][j] += mult[f] * x
            zt = [[zyg[a][i] + sum(sum(bij * wj for bij, wj in zip(blocks[a][b][i], w[b])) for b in range(nG))
                   for i in range(J)] for a in range(nG)]
            ata = [[sum(x * y * blocks[a][b][i][j] for a, i, x in tp for b, j, y in tq) for tq in terms]
                   for tp in terms]
            sol = nnls_gram(ata, [sum(x * zt[a][i] for a, i, x in tp) for tp in terms])
            out = dict(mult)
            for (f, _), v in zip(mcols, sol[J:]):
                out[f] = v
            return sol[:J], out

        coef = k_step(scales(mult))
        cur = ssr(scales(mult), coef)
        it = 0
        while free:
            it += 1
            if it > GN_MAX_ITER:
                raise NotConverged(f"{self.name}: Gauss-Newton did not settle in {GN_MAX_ITER} iterations")
            to_coef, to_mult = gn_step(coef)
            t = 1.0
            while True:  # halve the step until the sum of squares falls
                c = [x + t * (y - x) for x, y in zip(coef, to_coef)]
                m = {f: v + t * (to_mult[f] - v) for f, v in mult.items()}
                new = ssr(scales(m), c)
                if new < cur or t < 1e-6:
                    break
                t /= 2
            # converged when the full step's linearised model promises no decrease beyond rounding: a
            # flat direction (a poorly determined multiplier) settles, a walk toward a boundary does not
            sc, to_sc = scales(mult), scales(to_mult)
            promised = cur - ssr_beta([[sc[a][j] * to_coef[j] + (to_sc[a][j] - sc[a][j]) * coef[j]
                                        for j in range(J)] for a in range(nG)])
            settled = promised <= GN_REL * cur + GN_ABS * mo.yy
            if new >= cur:  # no step lowers it
                if not settled:
                    raise NotConverged(f"{self.name}: Gauss-Newton could not lower the sum of squares "
                                       f"by the {promised:.3g} its step promised")
                break
            coef, mult, cur = c, m, new
            if settled:
                break
        coef = k_step(scales(mult))
        sc = scales(mult)
        beta = [0.0] * self.k
        for a in range(nG):
            for j in range(J):
                beta[zi[a][j]] = sc[a][j] * coef[j]
        return Solution(beta, coef, {(order[a], key): (mult[(a, key)] if identified.get((a, key)) else None)
                                     for a, key in mult}, it, anchor=self.anchor,
                        unanchored={key for key in self.keys if not has[0][key]})


@dataclass
class GroupFit:
    design: LinearDesign | ScaledDesign
    fit: Fit | None  # None when it did not converge
    solution: Solution | None
    error: str | None = None
    boot: list[Solution] = field(default_factory=list)
    boot_failed: int = 0
    block_boot: list[Solution] = field(default_factory=list)
    block_boot_failed: int = 0


@dataclass
class CrossValidation:
    blocks: int
    ssr: float | None  # None when a fold did not converge
    failed: int
    bins: int
    sst: float


@dataclass
class GroupFits:
    zcols: list[GColumn]
    split: Columns  # the full split's columns: model is "group model", per group's own share
    shares: dict[str, tuple[int, float]]  # group -> training tokens, share of list-price cost
    fits: list[GroupFit]  # model, per-model, proportional, then the three group fits
    cv: dict[str, CrossValidation]
    held_out: dict[str, dict[str, tuple[float, float, float] | None]]  # profile -> fit -> obs, pred, rmse
    n_boot: int
    support: dict[GColumn, int] = field(default_factory=dict)  # training bins with tokens per group column


def block_key(b: Bin) -> tuple[str, str]:
    """A cross-validation and block-bootstrap block: the bin's profile and UTC day."""
    return b.profile, b.start.astimezone(timezone.utc).date().isoformat()


def select_split(train_bins: list[Bin], min_share: float) -> Columns:
    """Per group, the columns reaching `min_share` of that group's list-price cost."""
    fitted, unfitted = [], []
    for g in GROUPS:
        cols = _select([b.groups.get(g, {}) for b in train_bins], min_share)
        fitted += [(f"{g} {m}", c) for m, c in cols.fitted]
        unfitted += [((f"{g} {m}", c), n, share) for (m, c), n, share in cols.unfitted]
    return Columns(fitted, unfitted)


def _split_col(col: Column) -> GColumn:
    g, m = col[0].split(" ", 1)
    return g, m, col[1]


def group_designs(cols: Columns, split: Columns) -> tuple[list[GColumn], list]:
    fitted = cols.fitted
    zset = {(g, m, c) for g in GROUPS for m, c in fitted} | {_split_col(c) for c in split.fitted}
    zcols = sorted(zset, key=lambda t: (GROUPS.index(t[0]), t[1], CATEGORIES.index(t[2])))
    zi = {col: i for i, col in enumerate(zcols)}
    k = len(zcols)
    models = sorted({m for m, _ in fitted})
    model = LinearDesign("model", [f"{m} {c}" for m, c in fitted],
                         [[(zi[(g, m, c)], 1.0) for g in GROUPS] for m, c in fitted], k)
    per_model = LinearDesign("per-model", models,
                             [[(zi[(g, m, c)], category_price(m, c)) for g in GROUPS for mm, c in fitted
                               if mm == m] for m in models], k)
    proportional = LinearDesign("proportional", ["all models"],
                                [[(zi[(g, m, c)], category_price(m, c)) for g in GROUPS for m, c in fitted]], k)
    z = {(g, j): zi[(g, m, c)] for g in GROUPS for j, (m, c) in enumerate(fitted)}
    uniform = ScaledDesign("group multiplier", fitted, ["all"], False, z, k)
    cats = [c for c in CATEGORIES if any(cc == c for _, cc in fitted)]
    by_cat = ScaledDesign("group x category multiplier", fitted, cats, True, z, k)
    full = LinearDesign("full split", [f"{g} {m} {c}" for g, m, c in map(_split_col, split.fitted)],
                        [[(zi[_split_col(col)], 1.0)] for col in split.fitted], k)
    return zcols, [model, per_model, proportional, uniform, by_cat, full]


def _stats(name: str, labels: list[str], params: list[float], rows: list[Row], y: list[float],
           beta: list[float]) -> Fit:
    pred = [predict(r, beta) for r in rows]
    ssr = sum((o - p) ** 2 for o, p in zip(y, pred))
    mean = sum(y) / len(y)
    sst = sum((o - mean) ** 2 for o in y)
    return Fit(name, labels, params, pred, math.sqrt(ssr / len(y)), 1 - ssr / sst if sst > 0 else None)


def fit_groups(wf_bins: dict[str, list[Bin]], train_bins: list[Bin], cols: Columns, profiles: Profiles,
               old: list[Fit], *, min_share: float, n_boot: int, seed: int) -> GroupFits:
    split = select_split(train_bins, min_share)
    zcols, designs = group_designs(cols, split)
    k = len(zcols)
    rows = group_rows(train_bins, zcols)
    y = [b.rise for b in train_bins]
    full = moments(rows, y, k)
    shares = _group_shares(train_bins)
    fits: list[GroupFit] = []
    for d, f in zip(designs, [*old, None, None, None]):
        if f is not None:  # the fits above: their own coefficients, carried onto the group columns
            sol = d.solution(f.coefficients)
            fits.append(GroupFit(d, f, sol))
            continue
        try:
            sol = d.solve(full)
        except NotConverged as e:
            fits.append(GroupFit(d, None, None, str(e)))
            continue
        labels = d.labels if isinstance(d, LinearDesign) else [f"{m} {c}" for m, c in d.cols]
        fits.append(GroupFit(d, _stats(d.name, labels, sol.params, rows, y, sol.beta), sol))
    new = [gf for gf in fits[3:] if gf.solution is not None]
    if n_boot > 0 and new:
        rng = random.Random(seed)  # the same resamples as `bootstrap`
        for _ in range(n_boot):
            counts = [0] * len(y)
            for _ in y:
                counts[rng.randrange(len(y))] += 1
            mo = moments(rows, y, k, counts)
            for gf in new:
                try:
                    gf.boot.append(gf.design.solve(mo, gf.solution))
                except NotConverged:
                    gf.boot_failed += 1
    blocks: dict[tuple[str, str], list[int]] = {}
    for i, b in enumerate(train_bins):
        blocks.setdefault(block_key(b), []).append(i)
    block_mo = [moments([rows[i] for i in idx], [y[i] for i in idx], k) for idx in blocks.values()]
    scaled = [gf for gf in new if isinstance(gf.design, ScaledDesign)]
    if n_boot > 0 and scaled:
        rng = random.Random(seed)
        for _ in range(n_boot):
            mo = Moments.zero(k)
            for _ in block_mo:
                mo.add(block_mo[rng.randrange(len(block_mo))])
            for gf in scaled:
                try:
                    gf.block_boot.append(gf.design.solve(mo, gf.solution))
                except NotConverged:
                    gf.block_boot_failed += 1
    mean = sum(y) / len(y)
    sst = sum((v - mean) ** 2 for v in y)
    cv_ssr = [0.0] * len(fits)
    cv_failed = [0] * len(fits)
    for out, idx in enumerate(blocks.values()):
        mo = Moments.zero(k)
        for other, bm in enumerate(block_mo):
            if other != out:
                mo.add(bm)
        for n, gf in enumerate(fits):
            try:
                sol = gf.design.solve(mo, gf.solution)
            except NotConverged:
                cv_failed[n] += 1
                continue
            cv_ssr[n] += sum((y[i] - predict(rows[i], sol.beta)) ** 2 for i in idx)
    cv = {gf.design.name: CrossValidation(len(blocks), None if f else s_, f, len(y), sst)
          for gf, s_, f in zip(fits, cv_ssr, cv_failed)}
    held_out: dict[str, dict[str, tuple[float, float, float] | None]] = {}
    for prof in sorted(p for p in wf_bins if p in profiles.profiles and not profiles.profiles[p][1]):
        bs = wf_bins[prof]
        if not bs:
            continue
        hrows = group_rows(bs, zcols)
        scale = profiles.scale(prof)
        held_out[prof] = {}
        for gf in fits:
            if gf.solution is None:
                held_out[prof][gf.design.name] = None
                continue
            pred = [scale * predict(r, gf.solution.beta) for r in hrows]
            rmse = math.sqrt(sum((b.rise - p) ** 2 for b, p in zip(bs, pred)) / len(bs))
            held_out[prof][gf.design.name] = (sum(b.rise for b in bs), sum(pred), rmse)
    support: dict[GColumn, int] = {}
    for row in rows:
        for i, _ in row:
            support[zcols[i]] = support.get(zcols[i], 0) + 1
    return GroupFits(zcols, split, shares, fits, cv, held_out, n_boot, support)


def _group_shares(train_bins: list[Bin]) -> dict[str, tuple[int, float]]:
    tokens = dict.fromkeys(GROUPS, 0)
    cost = dict.fromkeys(GROUPS, 0.0)
    for b in train_bins:
        for g, t in b.groups.items():
            for m, cs in t.items():
                for c in CATEGORIES:
                    tokens[g] += cs[c]
                    price = category_price(m, c)
                    if price is not None:
                        cost[g] += cs[c] * price
    total = sum(cost.values())
    return {g: (tokens[g], cost[g] / total if total > 0 else 0.0) for g in GROUPS}


def _iv(values: list[float], fmt=None) -> str:
    """` [5th, 95th]` of the values, empty when there are none."""
    if not values:
        return ""
    fmt = fmt or _mult
    lo, hi = interval(values)
    return f" [{fmt(lo)}, {fmt(hi)}]"


def _boot_line(kind: str, n: int, got: list, failed: int) -> str:
    return (f"    {kind} bootstrap: {n} resamples, {failed} did not converge and are left out"
            + ("" if got else "; no intervals"))


def _group_fit_lines(gf: GroupFit, wf: WindowFit, gfs: GroupFits) -> list[str]:
    d = gf.design
    if gf.fit is None:
        return [f"  fit {d.name}: did not converge ({gf.error}); left out of the comparison"]
    sol = gf.solution
    lines = _fit_lines(gf.fit, wf, sol.n_params)
    if gfs.n_boot:
        lines.append(_boot_line("bin", gfs.n_boot, gf.boot, gf.boot_failed))
    if isinstance(d, ScaledDesign):
        lines.append(f"    Gauss-Newton: {sol.iterations} iterations")
        if gfs.n_boot:
            lines.append(_boot_line("(profile, UTC day) block", gfs.n_boot, gf.block_boot, gf.block_boot_failed))
        lines += _multiplier_lines(gf, d)
        lines.append(f"    coefficients ({BASE} tokens; other groups' are these times their multiplier): "
                     "percent per million tokens [5th, 95th percentile, bin bootstrap]; percent per dollar")
        for j, (m, c) in enumerate(d.cols):
            k = sol.params[j]
            lines.append(f"    {m} {c}: {_num(k)}{_iv([b.params[j] for b in gf.boot], _num)}; "
                         f"{_num(k / category_price(m, c))}")
    else:
        lines += _split_lines(gf, d, gfs)
    return lines


def _multiplier_lines(gf: GroupFit, d: ScaledDesign) -> list[str]:
    sol = gf.solution

    left_out: list[str] = []

    def cell(f: tuple[str, str]) -> str:
        v = sol.multipliers.get(f)
        if v is None:
            return "-"
        out = _times(v)
        bin_draws = [b.multipliers[f] for b in gf.boot if b.multipliers.get(f) is not None]
        block_draws = [b.multipliers[f] for b in gf.block_boot if b.multipliers.get(f) is not None]
        out += _iv(bin_draws) + _iv(block_draws)
        gone = (len(gf.boot) - len(bin_draws), len(gf.block_boot) - len(block_draws))
        if any(gone):
            left_out.append(f"{f[0]} {f[1]} {gone[0]} / {gone[1]}")
        return out

    lines = [f"    multipliers vs {BASE} (= 1x) [5th, 95th percentile: bin bootstrap] [block bootstrap]:",
             f"      - : no tokens of the group there, or no {BASE} tokens to compare with"]
    head = ["group", *d.keys]
    table = [[g, *[cell((g, key)) for key in d.keys]] for g in OTHERS]
    widths = [max(len(r[i]) for r in [head, *table]) for i in range(len(head))]
    for r in [head, *table]:
        lines.append("      " + "  ".join(v.ljust(w) for v, w in zip(r, widths)).rstrip())
    if gf.boot or gf.block_boot:
        lines.append("      resamples left out of an interval because the multiplier is not identified in them "
                     "(bin / block): " + (", ".join(left_out) or "none"))
    lines += _diverged_lines(gf, d.keys, "      ")
    return lines


def _diverged_lines(gf: GroupFit, keys: list[str], indent: str) -> list[str]:
    """Where BASE's price fits at 0, in the fit on all bins and per bootstrap."""
    out = []
    for key in keys:
        n_bin = sum(key in b.diverged for b in gf.boot)
        n_block = sum(key in b.diverged for b in gf.block_boot)
        whole = key in gf.solution.diverged
        if not (n_bin or n_block or whole):
            continue
        where = (["the fit on all bins"] if whole else []) + (
            [f"{n_bin} bin / {n_block} block resamples"] if gf.boot or gf.block_boot else [])
        out.append(f"{indent}{BASE} price for {key} -> 0, so the multipliers there are unbounded (inf, counted "
                   f"at +inf in the intervals), in {' and '.join(where)}")
    return out


def _split_lines(gf: GroupFit, d: LinearDesign, gfs: GroupFits) -> list[str]:
    sol = gf.solution
    lines = []
    if gfs.split.unfitted:
        lines.append("    group columns not fitted (tokens, share of the group's list-price cost):")
        for (gm, c), n, share in gfs.split.unfitted:
            lines.append(f"      {gm} {c}: {n}, " + ("no list price" if share is None else f"{share:.4%}"))
    lines.append(f"    coefficients: percent per million tokens [5th, 95th percentile]; percent per dollar; "
                 f"ratio to the {BASE} column of the same model and category [5th, 95th percentile]; "
                 "training bins with tokens in the column")
    if gf.boot:
        lines.append("      (n left out): resamples without tokens in the column (or, for a ratio, in either "
                     f"column, or with the {BASE} coefficient 0), left out of that interval")
    idx = {label: i for i, label in enumerate(d.labels)}
    ncols = {g: sum(label.split(" ")[0] == g for label in d.labels) for g in GROUPS}
    zero = reach = thin = 0
    for p, label in enumerate(d.labels):
        g, m, c = label.split(" ")
        k = sol.params[p]
        draws = [b.params[p] for b in gf.boot if p not in b.absent]
        zero += k == 0
        reach += bool(draws) and interval(draws)[0] == 0
        line = f"      {label}: {_num(k)}{_iv(draws, _num)}" + _gone(len(gf.boot) - len(draws))
        line += f"; {_num(k / category_price(m, c))}"
        q = idx.get(f"{BASE} {m} {c}")
        if g != BASE and q is not None and sol.params[q] > 0:
            ratios = [b.params[p] / b.params[q] for b in gf.boot
                      if b.params[q] > 0 and p not in b.absent and q not in b.absent]
            line += f"; {_mult(k / sol.params[q])}x{_iv(ratios)}" + _gone(len(gf.boot) - len(ratios))
        bins = gfs.support.get((g, m, c), 0)
        line += f"; {bins} bins"
        if bins < ncols[g]:
            thin += 1
            line += f" (fewer than the {ncols[g]} {g} columns)"
        lines.append(line)
    lines.append(f"    {zero} of {len(d.labels)} coefficients are 0"
                 + (f"; {reach} intervals reach 0 (over the resamples with the column's tokens)" if gf.boot else "")
                 + f"; {thin} columns have tokens in fewer training bins than their group has columns")
    return lines


def _gone(n: int) -> str:
    return f" ({n} left out)" if n else ""


def _cv_lines(gfs: GroupFits) -> list[str]:
    cv0 = next(iter(gfs.cv.values()))
    lines = [f"out of sample: each (profile, UTC day) block of training bins left out in turn and predicted "
             f"from a fit on the rest; {cv0.blocks} blocks, {cv0.bins} bins",
             "  columns are those chosen on all training bins; a column with no tokens outside the left-out "
             "block is fitted as 0 there",
             "  CV r2 is 1 - CV SSR / the training bins' total sum of squares; held out: observed - predicted "
             "rise, and rmse, the fit on all training bins applied to the profile scaled by tier"]
    head = ["fit", "params", "r2", "rmse", "CV SSR", "CV rmse", "CV r2"]
    for prof in gfs.held_out:
        head += [f"{prof} diff", f"{prof} rmse"]
    table = []
    best = None
    for gf in gfs.fits:
        name = gf.design.name
        if gf.fit is None:
            table.append([name, *["-"] * (len(head) - 1)])
            continue
        cv = gfs.cv[name]
        row = [name, str(gf.solution.n_params), f"{gf.fit.r2:.4f}" if gf.fit.r2 is not None else "-",
               f"{gf.fit.rmse:.4f}"]
        if cv.ssr is None:
            row += [f"{cv.failed} folds did not converge", "-", "-"]
        else:
            rmse = math.sqrt(cv.ssr / cv.bins)
            row += [f"{cv.ssr:.3f}", f"{rmse:.4f}", f"{1 - cv.ssr / cv.sst:.4f}" if cv.sst > 0 else "-"]
            if best is None or rmse < best[1]:
                best = (name, rmse)
        for prof in gfs.held_out:
            h = gfs.held_out[prof].get(name)
            row += ["-", "-"] if h is None else [f"{h[0] - h[1]:+.1f} ({h[0]:.1f} / {h[1]:.1f})", f"{h[2]:.4f}"]
        table.append(row)
    widths = [max(len(r[i]) for r in [head, *table]) for i in range(len(head))]
    for r in [head, *table]:
        lines.append("  " + "  ".join(v.ljust(w) for v, w in zip(r, widths)).rstrip())
    if best is not None:
        lines.append(f"  lowest CV rmse: {best[0]}")
    return lines


def report_groups(wf: WindowFit) -> list[str]:
    gfs = wf.groups
    lines = ["entrypoint groups: sdk-cli (one-shot, no label of its own, or none recorded), cli (interactive), "
             "other (any other label); training tokens and share of list-price cost:"]
    for g, (n, share) in gfs.shares.items():
        lines.append(f"  {g}: {n}, {share:.2%}")
    for gf in gfs.fits[3:]:
        lines += _group_fit_lines(gf, wf, gfs)
    lines += _cv_lines(gfs)
    return lines


def cost_model_window(wf: WindowFit, profiles: Profiles, bin_minutes: int) -> dict:
    """The cost fit's coefficients for COST_GROUP tokens, with its bin-bootstrap intervals."""
    gf = wf.cost_fit
    coef = dict(zip(wf.columns.fitted, wf.cost_coefficients()))
    models = {}
    for m in sorted({m for m, _ in wf.columns.fitted}):
        models[m] = {c: coef.get((m, c)) for c in CATEGORIES}
    out = {"from": format_ts(min(b.start for b in wf.train_bins)),
           "until": format_ts(max(b.end for b in wf.train_bins)),
           "profiles": profiles.training, "bins": len(wf.train_bins), "bin_minutes": bin_minutes,
           "rmse": gf.fit.rmse, "r2": gf.fit.r2, "form": COST_FIT, "entrypoint_group": COST_GROUP}
    draws = [wf.cost_coefficients(b) for b in gf.boot]
    iv: dict[str, dict[str, list[float]]] = {}
    for j, (m, c) in enumerate(wf.columns.fitted):
        got = [d[j] for d in draws if d[j] is not None]
        if got and coef[(m, c)] is not None:
            iv.setdefault(m, {})[c] = list(interval(got))
    if iv:
        out["intervals"] = iv
    return {"unit": "percent", "tier": profiles.training_tier, "per_tokens": PER_TOKENS,
            "models": models, "fit": out}


def _num(v: float | None, digits: int = 4) -> str:
    if v is None:
        return "-"
    if v == 0:
        return "0"
    return f"{v:.{digits}g}"


def _fit_lines(f: Fit, wf: WindowFit, n_params: int | None = None) -> list[str]:
    n = len(f.coefficients) if n_params is None else n_params
    lines = [f"  fit {f.name}: {n} parameters, rmse {_num(f.rmse)} points, "
             f"r2 {_num(f.r2)}"]
    totals: dict[str, list[float]] = {}
    for b, p in zip(wf.train_bins, f.predicted):
        t = totals.setdefault(b.profile, [0.0, 0.0])
        t[0] += b.rise
        t[1] += p
    for prof, (obs, pred) in totals.items():
        lines.append(f"    {prof}: observed rise {obs:.1f}, predicted {pred:.1f}")
    if f.name in ("per-model", "proportional"):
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


def _times(v: float) -> str:
    """A multiplier: `1.25x`, or `inf` when unbounded."""
    return "inf" if v == math.inf else _mult(v) + "x"


def multiplier_lines(wf: WindowFit, reference: str | None) -> list[str]:
    """The cost model's coefficients per category as multiples of the reference model's, then the
    entrypoint groups' multipliers relative to COST_GROUP."""
    gf = wf.cost_fit
    head = (f"cost model ({COST_FIT} fit, priced for {COST_GROUP}-entrypoint tokens: ccc, brenn, ...): "
            f"multipliers vs {reference} (= 1x), per token category")
    lines = ratio_lines(wf.columns.fitted, wf.cost_coefficients(),
                        [wf.cost_coefficients(b) for b in gf.boot], reference, head)
    return lines + entrypoint_lines(gf)


def entrypoint_lines(gf: GroupFit) -> list[str]:
    """Each group's multiplier relative to COST_GROUP's, with block-bootstrap intervals."""
    sol = gf.solution
    lines = [f"entrypoint multipliers vs {COST_GROUP} (= 1x), the same for every model and category"
             + (" [5th, 95th percentile, (profile, UTC day) block bootstrap]" if gf.block_boot else "") + ":"]
    if "all" in sol.unanchored:
        return lines + [f"  none: no {COST_GROUP} tokens in the training bins, so nothing prices them; "
                        "the cost model's coefficients are null"]
    if "all" in sol.diverged:
        lines.append(f"  the {COST_GROUP} price fits at 0 ({COST_GROUP} tokens look free), so the cost model's "
                     "coefficients are 0 and the other entrypoints' multiples are unbounded")
    rows, gone = [[COST_GROUP, "1.00x"]], {}
    for g in OTHERS:
        v = sol.multipliers.get((g, "all"))
        if v is None:
            rows.append([g, "-"])
            continue
        draws = [b.multipliers[(g, "all")] for b in gf.block_boot if b.multipliers.get((g, "all")) is not None]
        if len(draws) < len(gf.block_boot):
            gone[g] = len(gf.block_boot) - len(draws)
        rows.append([g, _times(v) + _iv(draws)])
    width = max(len(r[0]) for r in rows)
    lines += [f"  {g.ljust(width)}  {cell}" for g, cell in rows]
    lines.append(f"  a token costs its model and category's multiple of {COST_GROUP}-entrypoint opus above, "
                 "times its entrypoint's multiple here; - : no tokens of that entrypoint, not determined")
    if gone:
        lines.append("  resamples left out of an interval because a multiplier is not determined in them: "
                     + ", ".join(f"{g} {n}" for g, n in gone.items()))
    n_div = sum("all" in b.diverged for b in gf.block_boot)
    if n_div:
        lines.append(f"  {COST_GROUP} price -> 0, so the multiples are unbounded, in {n_div} block resamples "
                     "(counted at +inf in the intervals)")
    return lines


def ratio_lines(fitted: list[Column], coef: list[float | None], samples: list[list[float | None]],
                reference: str | None, head: str) -> list[str]:
    """Each fitted model's coefficient per category as a multiple of the reference model's; a
    None coefficient, here or in a resample, is not determined."""
    if reference is None:
        return ["multipliers: no reference model (no fitted opus model; name one with --reference)"]
    if not any(m == reference for m, _ in fitted):
        return [f"multipliers: reference {reference} has no fitted column in this window"]
    idx = {col: i for i, col in enumerate(fitted)}
    ref_k = {c: coef[idx[(reference, c)]] for c in CATEGORIES if (reference, c) in idx}
    lines = [head + (" [5th, 95th percentile, bin bootstrap]" if samples else "") + ":"]
    if samples:
        lines.append(f"  the {reference} row's interval is its own coefficient's resamples over its fit; "
                     f"other rows' are each resample's ratio to {reference} in that resample")
    lines.append("  - : not fitted for that model or for the reference, or the reference coefficient is 0 "
                 "or not determined")
    zero_draws = 0
    table = [["1x =", *[_num(ref_k.get(c)) if c in ref_k else "-" for c in CATEGORIES]]]
    models = sorted({m for m, _ in fitted}, key=lambda m: (m != reference, m))
    for m in models:
        row = [m]
        for c in CATEGORIES:
            r = ref_k.get(c)
            if (m, c) not in idx or not r or coef[idx[(m, c)]] is None:
                row.append("-")
                continue
            j, k = idx[(m, c)], idx[(reference, c)]
            cell = _mult(coef[j] / r) + "x"
            if samples:
                if m == reference:
                    ratios = [d[j] / r for d in samples if d[j] is not None]
                else:
                    ratios = [d[j] / d[k] for d in samples if d[j] is not None and d[k]]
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
    if wf.groups is not None:
        lines += report_groups(wf)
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
             f"cost model fit: {COST_FIT}, priced for {COST_GROUP}-entrypoint tokens (ccc, brenn and any "
             f"other set label); the single-regime model fit is reported below for comparison",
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
