"""Excess over time across studies: a random-effects meta-regression on time.

The binned pools (``prevalence_synthesis``) answer "what is the excess at about
6 months?" with whatever cohorts reported something between 150 and 269 days.
This module fits one curve through every cohort's excess estimates at every
time point, so the excess can be read off at exactly 1, 2, 3, 6, 12 and 24
months, with a confidence interval, using all the data at once.

Model, for estimate j of cohort i (y = risk difference in percentage points,
s = its standard error, L = ln(months / 6)):

    y_ij = b0 + b1 L_ij [+ b2 L_ij^2] + u_i + w_ij + e_ij,
    u_i  ~ N(0, tau^2)    (one random intercept per cohort: repeat reports of a
                           cohort are correlated, not independent)
    w_ij ~ N(0, omega^2)  (estimates of one cohort also differ beyond their
                           sampling error: other definitions, strata, visits)
    e_ij ~ N(0, s_ij^2)

* tau and omega are estimated by REML (nested golden-section searches,
  deterministic). Without omega, a few very precise registry estimates that
  disagree within their cohort inflate the multiplier below (to 50+) and
  with it every interval;
* the coefficient covariance gets the Knapp-Hartung-type multiplier
  max(1, r'V^-1 r / (n - p)), never narrower than the model-based one, and
  intervals use t with (cohorts - p) degrees of freedom;
* a straight line in log time by default; the quadratic term is kept only when
  there are at least 8 cohorts over at least 3 time bins AND its own interval
  excludes zero (curvature the data clearly support, not an artefact of sparse
  ends); below 3 cohorts or 2 time bins, no curve;
* predictions are made only inside the observed time range (no extrapolation),
  and each carries ``n_near``: cohorts with an estimate within a factor of 1.5
  of that time. Fewer than 3 means the value leans on the curve's shape more
  than on data at that time (the page marks it).

Points are the studies the binned excess pools chose (one per cohort per time
bin and severity class), so the curve uses the same evidence as the forest
plots. ``app/birds-eye-reviews/post-viral-symptoms/timecurve.ts`` is a line-
for-line port so the website can refit on a filtered subset.
"""
from __future__ import annotations

import math
from collections import defaultdict

from ber_core import meta_analysis as ma

SCHEMA = "prevalence-timecurve/1"
DAYS_PER_MONTH = 30.4375
PREDICT_MONTHS = (1, 2, 3, 6, 12, 24)
MIN_COHORTS = 3
MIN_COHORTS_QUADRATIC = 8
GRID_POINTS = 40
GOLDEN_ITERS = 80
#: Iterations per dimension of the nested (tau, omega) search: 40 golden steps
#: shrink the bracket by 0.618^40 ~ 4e-9 of its width.
GOLDEN_ITERS_2D = 40


def _design(l: float, p: int) -> list[float]:
    return [1.0, l, l * l][:p]


def _solve(a: list[list[float]], b: list[float]) -> list[float] | None:
    """Gauss-Jordan with partial pivoting for the tiny normal equations."""
    n = len(b)
    m = [row[:] + [b[i]] for i, row in enumerate(a)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(m[r][col]))
        if abs(m[piv][col]) < 1e-12:
            return None
        m[col], m[piv] = m[piv], m[col]
        div = m[col][col]
        m[col] = [v / div for v in m[col]]
        for r in range(n):
            if r != col and m[r][col] != 0.0:
                f = m[r][col]
                m[r] = [vr - f * vc for vr, vc in zip(m[r], m[col])]
    return [m[i][n] for i in range(n)]


def _inverse(a: list[list[float]]) -> list[list[float]] | None:
    n = len(a)
    cols = []
    for j in range(n):
        e = [1.0 if i == j else 0.0 for i in range(n)]
        x = _solve(a, e)
        if x is None:
            return None
        cols.append(x)
    return [[cols[j][i] for j in range(n)] for i in range(n)]


def _gls(blocks: list[list[tuple]], tau2: float, p: int, omega2: float = 0.0):
    """X'V^-1X, X'V^-1y, y'V^-1y and log|V| for block-diagonal
    V_i = diag(s^2 + omega^2) + tau^2 11' (Sherman-Morrison per cohort)."""
    xtx = [[0.0] * p for _ in range(p)]
    xty = [0.0] * p
    yty = 0.0
    logdet = 0.0
    for block in blocks:
        d_inv = [1.0 / (s * s + omega2) for _l, _y, s in block]
        xs = [_design(l, p) for l, _y, _s in block]
        ys = [y for _l, y, _s in block]
        sum_dinv = sum(d_inv)
        c = tau2 / (1.0 + tau2 * sum_dinv)
        u = [sum(d_inv[j] * xs[j][a] for j in range(len(block))) for a in range(p)]  # X'D^-1 1
        v = sum(d_inv[j] * ys[j] for j in range(len(block)))                        # y'D^-1 1
        for a in range(p):
            for b in range(p):
                xtx[a][b] += sum(d_inv[j] * xs[j][a] * xs[j][b] for j in range(len(block))) - c * u[a] * u[b]
            xty[a] += sum(d_inv[j] * xs[j][a] * ys[j] for j in range(len(block))) - c * u[a] * v
        yty += sum(d_inv[j] * ys[j] * ys[j] for j in range(len(block))) - c * v * v
        logdet += sum(math.log(s * s + omega2) for _l, _y, s in block) + math.log(1.0 + tau2 * sum_dinv)
    return xtx, xty, yty, logdet


def _logdet(a: list[list[float]]) -> float | None:
    """log det of a small SPD matrix (Cholesky)."""
    n = len(a)
    low = [[0.0] * n for _ in range(n)]
    for i in range(n):
        for j in range(i + 1):
            s = a[i][j] - sum(low[i][k] * low[j][k] for k in range(j))
            if i == j:
                if s <= 0:
                    return None
                low[i][i] = math.sqrt(s)
            else:
                low[i][j] = s / low[j][j]
    return 2.0 * sum(math.log(low[i][i]) for i in range(n))


def _reml(blocks, tau2: float, p: int, omega2: float = 0.0) -> float:
    """-2 x restricted log-likelihood (up to a constant); lower is better."""
    xtx, xty, yty, logdet = _gls(blocks, tau2, p, omega2)
    beta = _solve(xtx, xty)
    ld = _logdet(xtx)
    if beta is None or ld is None:
        return math.inf
    quad = yty - sum(b * v for b, v in zip(beta, xty))  # r'V^-1 r
    return logdet + ld + quad


def _golden(f, lo: float, hi: float, iters: int = GOLDEN_ITERS) -> float:
    g = (math.sqrt(5) - 1) / 2
    a, b = lo, hi
    c, d = b - g * (b - a), a + g * (b - a)
    fc, fd = f(c), f(d)
    for _ in range(iters):
        if fc <= fd:
            b, d, fd = d, c, fc
            c = b - g * (b - a)
            fc = f(c)
        else:
            a, c, fc = c, d, fd
            d = a + g * (b - a)
            fd = f(d)
    return (a + b) / 2


def _variances(blocks: list, p_terms: int, spread: float) -> tuple[float, float]:
    """(tau, omega) minimising REML: golden search on omega, each step with
    its best tau; the boundaries (either or both zero) are checked too."""
    hi = max(2.0 * spread, 1e-6)

    def best_tau(omega: float) -> float:
        tau = _golden(lambda t: _reml(blocks, t * t, p_terms, omega * omega), 0.0, hi, GOLDEN_ITERS_2D)
        return tau if _reml(blocks, tau * tau, p_terms, omega * omega) < _reml(blocks, 0.0, p_terms, omega * omega) else 0.0

    omega = _golden(lambda w: _reml(blocks, best_tau(w) ** 2, p_terms, w * w), 0.0, hi, GOLDEN_ITERS_2D)
    options = [(best_tau(omega), omega), (best_tau(0.0), 0.0)]
    return min(options, key=lambda o: _reml(blocks, o[0] ** 2, p_terms, o[1] ** 2))


def _fit(blocks: list, p_terms: int, n: int, k: int, spread: float, level: float):
    tau, omega = _variances(blocks, p_terms, spread)
    xtx, xty, yty, _ = _gls(blocks, tau * tau, p_terms, omega * omega)
    beta = _solve(xtx, xty)
    cov = _inverse(xtx)
    if beta is None or cov is None:
        return None
    quad = yty - sum(b * v for b, v in zip(beta, xty))
    mult = max(1.0, quad / (n - p_terms)) if n > p_terms else 1.0
    cov = [[c * mult for c in row] for row in cov]
    df = max(1, k - p_terms)
    crit = ma.t_ppf(1 - (1 - level) / 2, df)
    return {"tau": tau, "omega": omega, "beta": beta, "cov": cov, "mult": mult, "df": df,
            "crit": crit, "p": p_terms}


def fit_curve(points: list[dict], *, level: float = 0.95) -> dict | None:
    """Fit the curve to ``points`` = [{cohort, months, y, se, ...}].

    Returns None when there is too little to fit; else the model, its
    coefficients, predictions at :data:`PREDICT_MONTHS` inside the observed
    range, and a grid for drawing the curve with its band."""
    pts = [p for p in points if p.get("months") and p["months"] > 0 and p.get("se")
           and p["se"] > 0 and p.get("y") is not None and math.isfinite(p["y"])]
    cohorts = sorted({p["cohort"] for p in pts})
    bins = {p.get("bin") for p in pts}
    k = len(cohorts)
    if k < MIN_COHORTS or len(bins) < 2:
        return None
    by = defaultdict(list)
    for q in sorted(pts, key=lambda q: (q["cohort"], q["months"], q.get("row") or "")):
        by[q["cohort"]].append((math.log(q["months"] / 6.0), q["y"], q["se"]))
    blocks = [by[c] for c in cohorts]
    ys = [q["y"] for q in pts]
    n = len(pts)
    spread = max(ys) - min(ys)
    fit = _fit(blocks, 2, n, k, spread, level)
    if k >= MIN_COHORTS_QUADRATIC and len(bins) >= 3:
        quad = _fit(blocks, 3, n, k, spread, level)
        if quad is not None:
            se2 = math.sqrt(max(quad["cov"][2][2], 0.0))
            if se2 > 0 and abs(quad["beta"][2]) / se2 > quad["crit"]:
                fit = quad
    if fit is None:
        return None
    beta, cov, p_terms, crit = fit["beta"], fit["cov"], fit["p"], fit["crit"]
    t_lo = min(p["months"] for p in pts)
    t_hi = max(p["months"] for p in pts)

    def predict(months: float, near: bool = False) -> dict:
        x = _design(math.log(months / 6.0), p_terms)
        value = sum(b * xi for b, xi in zip(beta, x))
        var = sum(x[a] * cov[a][b] * x[b] for a in range(p_terms) for b in range(p_terms))
        se = math.sqrt(max(var, 0.0))
        out = {"months": round(months, 4), "value": round(value, 4),
               "ci_low": round(value - crit * se, 4), "ci_high": round(value + crit * se, 4)}
        if near:
            out["n_near"] = len({q["cohort"] for q in pts if months / 1.5 <= q["months"] <= months * 1.5})
        return out

    grid = []
    if t_hi > t_lo:
        for i in range(GRID_POINTS):
            grid.append(predict(math.exp(math.log(t_lo) + (math.log(t_hi) - math.log(t_lo)) * i / (GRID_POINTS - 1))))
    return {
        "form": "quadratic_log_time" if p_terms == 3 else "linear_log_time",
        "k": k, "n": n, "df": fit["df"],
        "tau": round(fit["tau"], 4), "omega": round(fit["omega"], 4),
        "multiplier": round(fit["mult"], 4),
        "beta": [round(b, 6) for b in beta],
        "range_months": [round(t_lo, 3), round(t_hi, 3)],
        "predictions": [predict(m, near=True) for m in PREDICT_MONTHS if t_lo * 0.999 <= m <= t_hi * 1.001],
        "grid": grid,
    }


CURVE_DIMS = ("exposure_class", "outcome_family", "comparator_class")


def curve_points(excess_pools: list[dict]) -> dict:
    """Points per curve: the chosen studies of every point-prevalence
    risk-difference excess pool, grouped by infection, outcome family and
    comparison group (all severity classes together)."""
    out: dict = defaultdict(list)
    for pool in excess_pools:
        if pool.get("measure") != "risk_difference" or pool.get("estimand_family") != "prevalence":
            continue
        key = tuple(pool[d] for d in CURVE_DIMS)
        for s in pool.get("studies") or []:
            if s.get("time_days") is None or s.get("se") is None or s.get("value") is None:
                continue
            out[key].append({"cohort": s.get("cohort_id") or s["paper_id"], "paper": s["paper_id"],
                             "row": s["row_id"], "months": s["time_days"] / DAYS_PER_MONTH,
                             "bin": pool["time_bin"], "severity": pool["severity_class"],
                             "y": s["value"], "se": s["se"]})
    return out


def build_curves(excess_pools: list[dict], *, level: float = 0.95) -> list[dict]:
    curves = []
    for key, pts in sorted(curve_points(excess_pools).items()):
        fit = fit_curve(pts, level=level)
        if fit is None:
            continue
        curves.append({**dict(zip(CURVE_DIMS, key)), "measure": "risk_difference",
                       "estimand_family": "prevalence", "unit": "percentage_points", **fit})
    return curves
