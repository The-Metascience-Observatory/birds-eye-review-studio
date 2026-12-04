"""Excess over time across studies (ber_core.prevalence_timecurve)."""
import math
import random

import pytest

from ber_core import prevalence_timecurve as tc


def _wls(points, tau2, quadratic=False):
    """Closed-form weighted least squares for one point per cohort."""
    rows = [(math.log(p["months"] / 6.0), p["y"], 1.0 / (p["se"] ** 2 + tau2)) for p in points]
    p = 3 if quadratic else 2
    xtx = [[sum(w * tc._design(l, p)[a] * tc._design(l, p)[b] for l, _y, w in rows) for b in range(p)]
           for a in range(p)]
    xty = [sum(w * tc._design(l, p)[a] * y for l, y, w in rows) for a in range(p)]
    return tc._solve(xtx, xty)


def _cohorts(n, rng, per=1, b0=10.0, b1=-3.0, tau=2.0, se=1.0):
    pts = []
    months = [1, 2, 3, 6, 12, 24]
    for i in range(n):
        u = rng.gauss(0, tau)
        for m in rng.sample(months, per):
            l = math.log(m / 6.0)
            pts.append({"cohort": f"c{i}", "months": m, "bin": f"{m}m",
                        "y": b0 + b1 * l + u + rng.gauss(0, se), "se": se})
    return pts


def test_one_point_per_cohort_is_weighted_least_squares():
    rng = random.Random(1)
    pts = _cohorts(6, rng)
    fit = tc.fit_curve(pts)
    assert fit["form"] == "linear_log_time"
    beta = _wls(pts, fit["tau"] ** 2)
    assert fit["beta"] == pytest.approx(beta, abs=1e-5)


def test_reml_tau_is_the_minimum():
    rng = random.Random(2)
    pts = _cohorts(12, rng, per=2)
    fit = tc.fit_curve(pts)
    blocks = {}
    for q in pts:
        blocks.setdefault(q["cohort"], []).append((math.log(q["months"] / 6), q["y"], q["se"]))
    blocks = [blocks[c] for c in sorted(blocks)]
    p = 3 if fit["form"] == "quadratic_log_time" else 2
    best = min((tc._reml(blocks, (t / 100) ** 2, p), t / 100) for t in range(0, 1000))
    assert fit["tau"] == pytest.approx(best[1], abs=0.02)


def test_recovers_a_known_trend_and_its_shape():
    rng = random.Random(3)
    pts = _cohorts(60, rng, per=3, b0=10.0, b1=-3.0, tau=1.0, se=0.5)
    fit = tc.fit_curve(pts)
    assert fit["form"] == "linear_log_time"  # the truth is a straight line
    assert fit["beta"][0] == pytest.approx(10.0, abs=0.6)
    assert fit["beta"][1] == pytest.approx(-3.0, abs=0.5)
    six = next(p for p in fit["predictions"] if p["months"] == 6)
    assert six["ci_low"] < six["value"] < six["ci_high"]
    assert abs(six["value"] - 10.0) < 3.0   # one draw: closeness, not coverage


def test_curvature_is_kept_only_when_the_data_support_it():
    rng = random.Random(6)
    pts = _cohorts(60, rng, per=3, b0=10.0, b1=0.0, tau=1.0, se=0.5)
    for p in pts:  # a clear hump: excess peaks at 6 months
        p["y"] -= 4.0 * math.log(p["months"] / 6.0) ** 2
    fit = tc.fit_curve(pts)
    assert fit["form"] == "quadratic_log_time"
    assert fit["beta"][2] == pytest.approx(-4.0, abs=0.6)
    assert all("n_near" in p for p in fit["predictions"])


def test_repeat_reports_of_a_cohort_are_not_independent():
    """Duplicating every cohort's estimates at the same times must not narrow
    the interval the way independent studies would."""
    rng = random.Random(4)
    pts = _cohorts(10, rng, per=2, tau=3.0)
    once = tc.fit_curve(pts)
    twice = tc.fit_curve(pts + [{**p, "months": p["months"] * 1.01} for p in pts])
    w1 = once["predictions"][0]["ci_high"] - once["predictions"][0]["ci_low"]
    w2 = twice["predictions"][0]["ci_high"] - twice["predictions"][0]["ci_low"]
    assert w2 > 0.6 * w1  # independent doubling would give about 1/sqrt(2) = 0.71 or less


def test_no_extrapolation_and_minimum_data():
    rng = random.Random(5)
    pts = [p for p in _cohorts(5, rng) if 2 <= p["months"] <= 12]
    fit = tc.fit_curve(pts)
    if fit:
        assert all(2 <= p["months"] <= 12 for p in fit["predictions"])
    assert tc.fit_curve(pts[:2]) is None
    one_bin = [{**p, "bin": "6m", "months": 6} for p in _cohorts(5, rng)]
    assert tc.fit_curve(one_bin) is None


def test_curves_come_from_the_chosen_studies_of_excess_pools():
    pool = {"measure": "risk_difference", "estimand_family": "prevalence", "exposure_class": "covid",
            "outcome_family": "fatigue", "comparator_class": "uninfected", "time_bin": "6m",
            "severity_class": "non_hospitalised",
            "studies": [{"paper_id": f"10.1000/p{i}", "cohort_id": f"c{i}", "row_id": f"r{i}",
                         "time_days": 182.6 * (1 + i % 3), "value": 5.0 + i, "se": 1.0} for i in range(5)]}
    other = {**pool, "measure": "odds_ratio"}
    pts = tc.curve_points([pool, other])
    assert list(pts) == [("covid", "fatigue", "uninfected")]
    assert len(pts[("covid", "fatigue", "uninfected")]) == 5


def test_precise_estimates_that_disagree_within_a_cohort_do_not_blow_up_the_interval():
    """Registry cohorts report several very precise estimates (other
    definitions, strata) that differ beyond their sampling error. Without a
    within-cohort variance the multiplier explodes and so does every interval.
    Over repeated draws the 95% interval must keep roughly nominal coverage."""
    covered, widths, omegas = 0, [], []
    draws = 20
    for seed in range(draws):
        rng = random.Random(1000 + seed)
        pts = []
        for i in range(40):
            u = rng.gauss(0, 3.0)
            for m in (3, 6, 12):
                se = 0.1 if i < 10 else 2.0          # ten big registry cohorts
                pts.append({"cohort": f"c{i}", "months": m, "bin": f"{m}m",
                            "y": 10.0 + u + rng.gauss(0, 4.0) + rng.gauss(0, se), "se": se})
        fit = tc.fit_curve(pts)
        assert fit["multiplier"] < 3.0
        six = next(p for p in fit["predictions"] if p["months"] == 6)
        covered += six["ci_low"] <= 10.0 <= six["ci_high"]
        widths.append(six["ci_high"] - six["ci_low"])
        omegas.append(fit["omega"])
    assert covered >= 0.8 * draws
    assert sum(widths) / draws < 6.0
    assert 3.0 < sum(omegas) / draws < 5.0   # the true omega is 4
