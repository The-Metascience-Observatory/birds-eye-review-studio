"""Prevalence synthesis: time bins, pairing, variances, pooling rules, cohorts, bundle."""
import copy
import csv
import json
import math
import subprocess
import sys
from pathlib import Path

import pytest

from ber_core import prevalence_synthesis as ps

REPO = Path(__file__).resolve().parents[1]

CONFIG = {
    "topic": {"name": "Post-infection symptoms test"},
    "prevalence": {
        "min_follow_up_days": 28,
        "exposure_categories": ["covid_19", "influenza", "none"],
        "comparator_types": ["uninfected_population", "other_infection", "test_negative"],
        "outcome_domains": ["any_symptom", "fatigue", "other"],
    },
}


def _tp(value=6, unit="months", time_zero="infection_or_positive_test"):
    return {"value": value, "unit": unit, "actual_days": None, "offset_days": None,
            "window_low": None, "window_high": None, "time_zero": time_zero,
            "label": f"{value} {unit}"}


def _est(eid, gid, k, n, *, label="Fatigue", domain="fatigue", value=6, unit="months",
         estimand="point_prevalence", conditional=False, baseline="counted_regardless",
         time_zero="infection_or_positive_test", ci=(None, None)):
    return {
        "estimate_id": eid, "group_id": gid, "subgroup_stratifier": "none",
        "subgroup_label": None, "outcome_label": label, "outcome_domain": domain,
        "definition_class": "single_symptom_report", "definition_detail": None,
        "baseline_handling": baseline, "estimand": estimand,
        "time_point": _tp(value, unit, time_zero),
        "numerator": k, "denominator": n, "denominator_basis": "assessed_at_time_point",
        "conditional_on_outcome": conditional,
        "percent": round(100 * k / n, 1), "percent_type": "crude", "value_operator": "=",
        "ci_low": ci[0], "ci_high": ci[1], "ci_level": 95, "rate_value": None, "rate_unit": None,
        "value_source": "verbatim", "quote": f"{k} of {n}", "location": "Table 2",
        "confidence": 0.95, "confidence_note": None,
    }


def _group(gid, role, exposure, *, ctype=None, severity="community_not_hospitalised",
           n=1000, confirmation="pcr"):
    return {"group_id": gid, "label": f"{exposure} group {gid}", "role": role,
            "exposure": exposure, "exposure_detail": None,
            "exposure_confirmation": confirmation if role == "exposed" else "not_applicable",
            "comparator_type": ctype, "comparator_matching": None, "subset_of_group_id": None,
            "acute_severity": severity if role == "exposed" else "not_applicable",
            "percent_hospitalised": None, "age_group": "adults", "age_central": None,
            "age_central_type": None, "percent_female": None, "variant_era": "pre_delta",
            "vaccination_status": "unvaccinated", "n_enrolled": n,
            "n_enrolled_source": "verbatim", "n_enrolled_quote": None, "group_note": None}


def _record(pid, *, k1=127, n1=1000, k2=87, n2=1000, cohort="Alpha Cohort",
            country="Norway", start="2020-03", end="2020-12", rob="some_concerns",
            estimates=None, contrasts=None, value=6):
    return {
        "paper_id": pid,
        "eligibility": {"reports_prevalence": True, "ineligible_reason": None, "note": None},
        "study": {"cohort_name": cohort, "related_reports_note": None,
                  "design_type": "prospective_cohort", "data_source": "questionnaire",
                  "countries": [country], "setting": "community sample",
                  "recruitment_start": start, "recruitment_end": end,
                  "sampling_frame": "population_based", "sampling_frame_detail": None,
                  "selected_for_symptoms": False, "n_eligible_or_invited": None,
                  "n_participated": n1 + n2, "response_or_retention_note": None,
                  "study_source": "verbatim"},
        "groups": [_group("G1", "exposed", "covid_19", n=n1),
                   _group("G2", "comparator", "none", ctype="uninfected_population", n=n2)],
        "estimates": estimates if estimates is not None else [
            _est("E1", "G1", k1, n1, value=value),
            _est("E2", "G2", k2, n2, value=value, time_zero="not_applicable")],
        "contrasts": contrasts or [],
        "risk_of_bias": {"overall": rob},
        "figure_only_data": False, "tables_cited_but_absent": [],
        "supplement_referenced_for_estimates": False, "source_conflicts": [],
        "extractor_notes": None,
        "_key": pid.replace("/", "--"), "_origin": "pipeline", "_status": "ok",
    }


def _rd_contrast(cid, value, lo, hi, *, adjusted, label="Fatigue"):
    return {"contrast_id": cid, "exposed_group_id": "G1", "comparator_group_id": "G2",
            "subgroup_stratifier": "none", "subgroup_label": None,
            "outcome_label": label, "outcome_domain": "fatigue", "time_point": _tp(),
            "measure": "risk_difference", "value": value, "ci_low": lo, "ci_high": hi,
            "ci_level": 95, "p_value": None, "p_value_operator": "=", "adjusted": adjusted,
            "model_label": "adjusted" if adjusted else "crude", "adjustment_variables": [],
            "quote": f"{value} ({lo} to {hi})", "location": "Table 3", "confidence": 0.95,
            "confidence_note": None}


def _cohorts(records):
    strong, _ = ps.candidate_pairs(records)
    return ps.assign_cohorts(records, strong)


def _run(records, **kw):
    return ps.synthesize(records, CONFIG, cohorts=_cohorts(records), **kw)


def _pools(result, kind, **dims):
    return [p for p in result["bundle"]["pools"][kind]
            if all(p.get(k) == v for k, v in dims.items())]


# --- time bins -----------------------------------------------------------------------

@pytest.mark.parametrize("days,expected", [
    (27, None), (28, "1m"), (59.9, "1m"), (60, "2m"), (89, "2m"), (90, "3m"),
    (149, "3m"), (150, "6m"), (182.6, "6m"), (269, "6m"), (270, "12m"), (365, "12m"),
    (539, "12m"), (540, "24m"), (730, "24m"), (899, "24m"), (900, "36m+"), (3650, "36m+"),
    (None, None),
])
def test_time_bins(days, expected):
    assert ps.time_bin(days) == expected


def test_estimate_time_uses_offset_and_actual_days():
    rec = _record("10.1/a", estimates=[
        {**_est("E1", "G1", 10, 100), "time_point": {**_tp(12), "offset_days": 358}}])
    corpus = ps.build_corpus([rec], CONFIG)
    row = corpus.estimates[0]
    assert row["time_bin"] == "24m"
    assert row["time_days"] == pytest.approx(12 * 30.4375 + 358, abs=0.1)


# --- effect sizes ---------------------------------------------------------------------

def test_risk_difference_and_variance():
    e = {"proportion": 0.127, "denominator": 1000}
    c = {"proportion": 0.087, "denominator": 1000}
    rd, se = ps.risk_difference(e, c)
    assert rd == pytest.approx(4.0)
    expected = math.sqrt(0.127 * 0.873 / 1000 + 0.087 * 0.913 / 1000) * 100
    assert se == pytest.approx(expected)


def test_risk_difference_zero_cells_and_missing_n():
    rd, se = ps.risk_difference({"proportion": 0.0, "denominator": 50},
                                {"proportion": 0.0, "denominator": 50})
    assert rd == 0 and se > 0                       # continuity correction, no zero SE
    assert ps.risk_difference({"proportion": 0.1, "denominator": None},
                              {"proportion": 0.05, "denominator": 100}) is None
    # a reported CI stands in for the missing denominator
    rd, se = ps.risk_difference({"proportion": 0.1, "denominator": None,
                                 "ci_low": 8.04, "ci_high": 11.96, "ci_level": 95},
                                {"proportion": 0.05, "denominator": 100})
    assert rd == pytest.approx(5.0) and se > 0


def test_pairing_exposed_with_comparator():
    rec = _record("10.1/a")
    corpus = ps.build_corpus([rec], CONFIG)
    pairs = ps.pair_estimates(corpus, ps.SynthesisOptions())
    assert len(pairs) == 1
    p = pairs[0]
    assert p["value"] == pytest.approx(4.0)
    assert p["comparator_class"] == "uninfected"
    assert p["exposed_row"].endswith("#E1") and p["comparator_row"].endswith("#E2")


def test_pairing_requires_same_outcome_estimand_and_time():
    rec = _record("10.1/a", estimates=[
        _est("E1", "G1", 127, 1000),
        _est("E2", "G2", 87, 1000, label="Tiredness"),                    # other label
        _est("E3", "G1", 127, 1000, label="Any symptom", domain="any_symptom", value=12),
        _est("E4", "G2", 87, 1000, label="Any symptom", domain="any_symptom", value=6),  # other time
        _est("E5", "G1", 50, 1000, label="Pain", domain="other", estimand="duration_at_least"),
        _est("E6", "G2", 30, 1000, label="Pain", domain="other"),         # other estimand
    ])
    pairs = ps.pair_estimates(ps.build_corpus([rec], CONFIG), ps.SynthesisOptions())
    assert pairs == []


def test_conditional_estimates_are_excluded():
    rec = _record("10.1/a", estimates=[
        _est("E1", "G1", 127, 1000, conditional=True),
        _est("E2", "G2", 87, 1000)])
    corpus = ps.build_corpus([rec], CONFIG)
    assert corpus.estimates[0]["excluded_reason"] == "conditional_on_outcome"
    assert ps.pair_estimates(corpus, ps.SynthesisOptions()) == []


def test_removed_and_ineligible_entries_are_excluded():
    rec = _record("10.1/a")
    rec["estimates"][0]["verification"] = {"status": "removed", "reason": "not in paper"}
    corpus = ps.build_corpus([rec], CONFIG)
    assert corpus.estimates[0]["excluded_reason"] == "removed_by_verification"
    inel = _record("10.1/b")
    inel["_status"] = "ineligible"
    corpus = ps.build_corpus([inel], CONFIG)
    assert all(r["excluded_reason"] == "status_ineligible" for r in corpus.estimates)


def test_validator_errors_exclude_the_entry():
    rec = _record("10.1/a")
    rec["estimates"][0]["percent"] = 50.0          # 127/1000 is 12.7%: percent_mismatch
    corpus = ps.build_corpus([rec], CONFIG)
    assert corpus.estimates[0]["excluded_reason"].startswith("validation_error")
    assert corpus.estimates[1]["excluded_reason"] is None


# --- pooling rules ---------------------------------------------------------------------

def test_reported_adjusted_contrast_preferred_over_crude_and_derived():
    rec = _record("10.1/a", contrasts=[_rd_contrast("C1", 4.1, 1.2, 7.0, adjusted=False),
                                        _rd_contrast("C2", 3.0, 0.5, 5.5, adjusted=True)])
    result = _run([rec])
    pools = _pools(result, "excess", outcome_family="fatigue", measure="risk_difference",
                   comparator_class="uninfected")
    assert len(pools) == 1
    (study,) = pools[0]["studies"]
    assert study["source"] == "reported_adjusted"
    assert study["value"] == 3.0
    assert study["se"] == pytest.approx((5.5 - 0.5) / (2 * 1.959964), rel=1e-4)
    assert pools[0]["k"] == 1 and pools[0]["pooled"] is None
    assert pools[0]["single_study"]["value"] == 3.0


def test_pooling_three_cohorts_reuses_meta_analysis():
    recs = [_record(f"10.1/{i}", k1=100 + 20 * i, k2=80, cohort=f"Cohort {name}",
                    country=country)
            for i, (name, country) in enumerate([("Alpha", "Norway"), ("Beta", "Chile"),
                                                 ("Gamma", "Japan")])]
    result = _run(recs)
    (pool,) = _pools(result, "excess", outcome_family="fatigue", measure="risk_difference")
    assert pool["k"] == 3
    pooled = pool["pooled"]
    assert pooled["ci_low"] < pooled["value"] < pooled["ci_high"]
    assert pooled["pi_low"] is not None                   # k >= 3 -> prediction interval
    assert pooled["method"]["tau2_method"] == "REML"
    assert sorted(pool["paper_ids"]) == ["10.1/0", "10.1/1", "10.1/2"]
    # same numbers as calling the shared engine directly
    from ber_core import meta_analysis as ma
    pts = [(s["value"], s["se"]) for s in pool["studies"]]
    direct = ma.pool(pts, tau2_method="REML", ci_method="modified_hksj", prediction_interval=True)
    assert pooled["value"] == pytest.approx(direct["pooled"], abs=1e-4)


def test_estimand_families_are_never_pooled_together():
    a = _record("10.1/a", cohort="Alpha", country="Norway")
    b = _record("10.1/b", cohort="Beta", country="Chile", estimates=[
        _est("E1", "G1", 200, 1000, estimand="duration_at_least"),
        _est("E2", "G2", 100, 1000, estimand="duration_at_least", time_zero="not_applicable")])
    result = _run([a, b])
    pools = _pools(result, "excess", outcome_family="fatigue", measure="risk_difference")
    assert sorted(p["estimand_family"] for p in pools) == ["duration_at_least", "prevalence"]
    assert all(p["k"] == 1 and p["pooled"] is None for p in pools)
    traj = _pools(result, "trajectories", outcome_family="fatigue", exposure_class="covid")
    assert sorted(p["estimand_family"] for p in traj) == ["duration_at_least", "prevalence"]


def test_ratios_never_mixed_with_differences_or_each_other():
    con = [_rd_contrast("C1", 4.0, 1.0, 7.0, adjusted=True),
           {**_rd_contrast("C2", 1.5, 1.2, 1.9, adjusted=True), "measure": "risk_ratio"},
           {**_rd_contrast("C3", 1.8, 1.3, 2.4, adjusted=True), "measure": "odds_ratio"}]
    result = _run([_record("10.1/a", contrasts=con)])
    measures = sorted(p["measure"] for p in _pools(result, "excess", outcome_family="fatigue"))
    assert measures == ["odds_ratio", "risk_difference", "risk_ratio"]
    (rr,) = _pools(result, "excess", measure="risk_ratio")
    assert rr["unit"] == "ratio"
    assert rr["studies"][0]["se"] == pytest.approx(
        (math.log(1.9) - math.log(1.2)) / (2 * 1.959964), rel=1e-4)


def test_one_estimate_per_cohort():
    # Two reports of the same cohort (same name, overlapping recruitment):
    # the larger denominator is kept, the other listed as dropped.
    a = _record("10.1/a", n1=500, n2=500, k1=60, k2=40)
    b = _record("10.1/b", n1=900, n2=900, k1=110, k2=70)
    result = _run([a, b])
    cohorts = {p["cohort_id"] for p in result["bundle"]["papers"]}
    assert len(cohorts) == 1
    (pool,) = _pools(result, "excess", outcome_family="fatigue", measure="risk_difference")
    assert pool["k"] == 1
    assert pool["paper_ids"] == ["10.1/b"]
    assert any("same cohort" in d["reason"] for d in pool["dropped"])


def test_select_one_per_cohort_tie_breaks_on_latest_report():
    cands = [{"paper_id": "p1", "cohort_id": "c", "row_id": "r1", "source": "estimate",
              "n": 100, "year": 2021},
             {"paper_id": "p2", "cohort_id": "c", "row_id": "r2", "source": "estimate",
              "n": 100, "year": 2023}]
    chosen, dropped = ps.select_one_per_cohort(cands)
    assert [c["paper_id"] for c in chosen] == ["p2"]
    assert dropped[0]["paper_id"] == "p1"


def test_sensitivity_filters():
    recs = [_record("10.1/a", cohort="Alpha", country="Norway", rob="high", k1=200),
            _record("10.1/b", cohort="Beta", country="Chile", k1=130),
            _record("10.1/c", cohort="Gamma", country="Japan", k1=140)]
    recs[2]["estimates"] = [
        _est("E1", "G1", 140, 1000, baseline="new_onset_only"),
        _est("E2", "G2", 87, 1000, baseline="new_onset_only", time_zero="not_applicable")]
    recs[1]["groups"][0]["exposure_confirmation"] = "self_report"
    result = _run(recs)
    (pool,) = _pools(result, "excess", outcome_family="fatigue", measure="risk_difference")
    sens = result["bundle"]["pools"]["sensitivity"][pool["pool_id"]]
    assert sorted(sens["exclude_high_risk_of_bias"]["paper_ids"]) == ["10.1/b", "10.1/c"]
    assert sens["new_onset_or_worsened_only"]["paper_ids"] == ["10.1/c"]
    assert sens["new_onset_or_worsened_only"]["single_study"] is not None
    assert sorted(sens["laboratory_confirmed_only"]["paper_ids"]) == ["10.1/a", "10.1/c"]
    assert sens["exclude_records_based_outcomes"]["k"] == 3
    assert len(sens["leave_one_out"]) == 3
    assert {r["omitted"] for r in sens["leave_one_out"]} == {"10.1/a", "10.1/b", "10.1/c"}


def test_head_to_head_covid_vs_influenza():
    rec = _record("10.1/a")
    rec["groups"][1] = _group("G2", "comparator", "influenza", ctype="other_infection")
    result = _run([rec])
    h2h = _pools(result, "head_to_head", outcome_family="fatigue")
    assert len(h2h) == 1 and h2h[0]["comparator_kind"] == "influenza"
    assert _pools(result, "excess", comparator_class="other_infection")
    assert not _pools(result, "excess", comparator_class="uninfected")


def test_same_exposure_contrast_is_neither_excess_nor_head_to_head():
    rec = _record("10.1/a")
    rec["groups"].append({**_group("G3", "exposed", "covid_19"), "vaccination_status": "vaccinated"})
    rec["contrasts"] = [{**_rd_contrast("C1", 2.0, 1.0, 3.0, adjusted=True),
                         "comparator_group_id": "G3"}]
    result = _run([rec])
    for kind in ("excess", "head_to_head"):
        for p in result["bundle"]["pools"][kind]:
            assert all(s["source"] == "derived_pair" for s in p["studies"])


def test_trajectory_pool_is_logit_proportion():
    recs = [_record(f"10.1/{i}", k1=k, cohort=f"Cohort {c}", country=c)
            for i, (k, c) in enumerate([(100, "Norway"), (200, "Chile"), (300, "Japan")])]
    result = _run(recs)
    (pool,) = _pools(result, "trajectories", outcome_family="fatigue", exposure_class="covid",
                     role="exposed")
    assert pool["k"] == 3 and pool["unit"] == "percent"
    assert 10 < pool["pooled"]["value"] < 30
    assert pool["pooled"]["pool_scale"] == "logit"


# --- cohort linking ----------------------------------------------------------------------

def test_cohort_rules():
    a = _record("10.1/a", cohort="Long-COVID in Scotland Study (Long-CISS)",
                country="United Kingdom", start="2021-05", end="2021-11")
    b = _record("10.1/b", cohort="Long-CISS", country="United Kingdom",
                start="2020-04", end="2022-05")
    c = _record("10.1/c", cohort="Bergen COVID-19 cohort", country="Norway",
                start="2020-02", end="2020-05")
    d = _record("10.1/d", cohort="Bergen 2004 Giardia outbreak cohort", country="Norway",
                start="2004", end="2004")
    e = _record("10.1/e", cohort=None, country="United Kingdom", start="2021-05", end="2021-11")
    e["study"]["setting"] = "Long-COVID in Scotland national testing study"
    strong, ambiguous = ps.candidate_pairs([a, b, c, d, e])
    assert {(x, y) for x, y, _ in strong} == {("10.1/a", "10.1/b")}
    assert ("10.1/a", "10.1/e") in {(x, y) for x, y, _ in ambiguous}
    cohorts = ps.assign_cohorts([a, b, c, d, e], strong)
    assert cohorts["10.1/a"]["cohort_id"] == cohorts["10.1/b"]["cohort_id"]
    assert len({v["cohort_id"] for v in cohorts.values()}) == 4
    # an LLM decision on the ambiguous pair joins it
    decisions = {ps._pair_id("10.1/a", "10.1/e"): {"same_cohort": True, "reason": "same study"}}
    cohorts = ps.assign_cohorts([a, b, c, d, e], strong, decisions, ambiguous)
    assert cohorts["10.1/e"]["cohort_id"] == cohorts["10.1/a"]["cohort_id"]
    assert "LLM" in cohorts["10.1/e"]["reason"]


def test_accept_parsers():
    batch = [("p1", "p2", "r")]
    got = ps.accept_cohort_decisions(batch, {ps._pair_id("p1", "p2"):
                                             {"same_cohort": False, "reason": "x"}})
    assert got[ps._pair_id("p1", "p2")]["same_cohort"] is False
    assert ps.accept_cohort_decisions(batch, {"other": {}}) == {}
    sym = ps.accept_symptoms(["Fatigue (FAS >= 22)", "Tiredness"],
                             {"Fatigue (FAS >= 22)": {"symptom": "Fatigue", "qualifier": "FAS >= 22"},
                              "tiredness": {"symptom": "fatigue", "qualifier": None}})
    assert sym["Fatigue (FAS >= 22)"] == {"symptom": "fatigue", "qualifier": "FAS >= 22",
                                          "source": "llm"}
    assert sym["Tiredness"]["symptom"] == "fatigue"


def _write_inputs(tmp_path, records):
    gold = tmp_path / "gold" / "extractions"
    gold.mkdir(parents=True)
    for rec in records:
        rec = copy.deepcopy(rec)
        key = rec.pop("_key")
        for k in [k for k in rec if k.startswith("_")]:
            rec.pop(k)
        (gold / f"{key}.json").write_text(json.dumps(rec), encoding="utf-8")
    import yaml
    cfg = tmp_path / "config.yaml"
    cfg.write_text(yaml.safe_dump(CONFIG), encoding="utf-8")
    return gold, cfg


def test_no_llm_linker_and_bundle_end_to_end(tmp_path):
    recs = [_record("10.1/a", n1=500, n2=500, k1=60, k2=40),
            _record("10.1/b", n1=900, n2=900, k1=110, k2=70),
            _record("10.1/c", cohort="Other study", country="Chile")]
    gold, cfg = _write_inputs(tmp_path, recs)
    out = tmp_path / "maps"
    run = subprocess.run([sys.executable, str(REPO / "steps" / "link_prevalence_cohorts.py"),
                          "--config", str(cfg), "--gold-dir", str(gold), "--out-dir", str(out),
                          "--no-llm"], capture_output=True, text=True, cwd=REPO)
    assert run.returncode == 0, run.stderr
    cohorts = json.loads((out / "prevalence_cohorts.json").read_text(encoding="utf-8"))
    assert cohorts["10.1/a"]["cohort_id"] == cohorts["10.1/b"]["cohort_id"]
    assert cohorts["10.1/c"]["cohort_id"] != cohorts["10.1/a"]["cohort_id"]
    symptoms = json.loads((out / "prevalence_symptom_map.json").read_text(encoding="utf-8"))
    assert symptoms["Fatigue"] == {"symptom": "fatigue", "qualifier": None, "source": "domain"}

    bundle_dir = tmp_path / "bundle"
    run = subprocess.run([sys.executable, str(REPO / "steps" / "synthesize_prevalence.py"),
                          "--config", str(cfg), "--gold-dir", str(gold),
                          "--cohorts", str(out / "prevalence_cohorts.json"),
                          "--symptom-map", str(out / "prevalence_symptom_map.json"),
                          "--citations", "--out-dir", str(bundle_dir)],
                         capture_output=True, text=True, cwd=REPO)
    assert run.returncode == 0, run.stderr
    bundle = json.loads((bundle_dir / "prevalence_bundle.json").read_text(encoding="utf-8"))
    assert set(bundle) == {"metadata", "pools", "series", "papers", "cohorts", "time_curves"}
    assert "quote" not in json.dumps(bundle)          # quotes live in the CSVs only
    assert set(bundle["pools"]) == {"excess", "head_to_head", "trajectories", "sensitivity"}
    meta = bundle["metadata"]
    assert meta["schema"] == ps.BUNDLE_SCHEMA
    assert meta["n_papers"] == 3 and meta["n_estimates"] == 6 and meta["n_cohorts"] == 2
    assert [b["id"] for b in meta["time_bins"]] == list(ps.TIME_BIN_IDS)
    paper = bundle["papers"][0]
    for f in ("paper_id", "key", "cohort_id", "design", "countries", "rob_overall", "flags",
              "first_author", "year"):
        assert f in paper
    series = [s for s in bundle["series"] if s["role"] == "exposed"]
    assert series and all(s["points"] for s in series)
    linked = [s for s in series if s["n_points"] == 2]
    assert linked, "two reports of one cohort at one time are kept as two points"
    with open(bundle_dir / "estimates.csv", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 6
    assert set(ps.ESTIMATE_COLUMNS) <= set(rows[0])
    assert rows[0]["time_bin"] == "6m" and rows[0]["quote"]
    with open(bundle_dir / "contrasts.csv", encoding="utf-8") as f:
        header = next(csv.reader(f))
    assert header == list(ps.CONTRAST_COLUMNS)


def test_every_pooled_number_traces_to_a_quote():
    rec = _record("10.1/a", contrasts=[_rd_contrast("C1", 3.0, 0.5, 5.5, adjusted=True)])
    result = _run([rec])
    rows = {r["row_id"]: r for r in result["estimates"] + result["contrasts"]}
    for kind in ("excess", "trajectories"):
        for pool in result["bundle"]["pools"][kind]:
            for s in pool["studies"]:
                refs = [r for r in (s.get("row_id"), s.get("exposed_row"), s.get("comparator_row"))
                        if r and " vs " not in r]
                assert refs and all(rows[r]["quote"] for r in refs)


def _coded_record(pid, cohort, country):
    """A Taquet-like health-record paper: coded 'period prevalence' plus an
    adjusted risk difference whose estimand must come from those estimates."""
    rec = _record(pid, cohort=cohort, country=country, estimates=[
        {**_est("E1", "G1", 64, 1000, estimand="period_prevalence"),
         "definition_class": "clinician_diagnosis_or_code"},
        {**_est("E2", "G2", 37, 1000, estimand="period_prevalence", time_zero="not_applicable"),
         "definition_class": "clinician_diagnosis_or_code"}],
        contrasts=[_rd_contrast("C1", 2.7, 2.2, 3.1, adjusted=True)])
    rec["study"]["data_source"] = "health_records_or_claims"
    return rec


def test_coded_health_record_outcomes_never_pool_with_symptom_prevalence():
    survey_a = _record("10.1/a", cohort="Alpha", country="Norway")
    survey_b = _record("10.1/b", cohort="Beta", country="Chile", k1=150)
    coded = _coded_record("10.1/c", "TriNetX", "United States")
    result = _run([survey_a, survey_b, coded])
    con = [r for r in result["contrasts"] if r["paper_id"] == "10.1/c"][0]
    assert con["estimand_family"] == "cumulative_incidence"
    assert con["estimand_source"] == "matched_estimate"
    est = [r for r in result["estimates"] if r["paper_id"] == "10.1/c"]
    assert all(r["estimand_family"] == "cumulative_incidence"
               and r["estimand_source"] == "coded_health_record" for r in est)
    pools = _pools(result, "excess", outcome_family="fatigue", measure="risk_difference")
    by_family = {p["estimand_family"]: p for p in pools}
    assert sorted(by_family["prevalence"]["paper_ids"]) == ["10.1/a", "10.1/b"]
    assert by_family["cumulative_incidence"]["paper_ids"] == ["10.1/c"]


def test_contrast_without_estimates_uses_data_source():
    rec = _coded_record("10.1/c", "Registry", "Denmark")
    rec["estimates"] = []
    con = _run([rec])["contrasts"][0]
    assert (con["estimand_family"], con["estimand_source"]) == (
        "cumulative_incidence", "inferred_from_data_source")
    rec["study"]["data_source"] = "questionnaire"
    con = _run([rec])["contrasts"][0]
    assert con["estimand_family"] == "prevalence"


def test_split_series_layout(tmp_path):
    recs = [_record("10.1/a"), _record("10.1/b", cohort="Beta", country="Chile", estimates=[
        _est("E1", "G1", 300, 1000, label="Any symptom", domain="any_symptom"),
        _est("E2", "G2", 200, 1000, label="Any symptom", domain="any_symptom",
             time_zero="not_applicable")])]
    result = _run(recs)
    ps.write_bundle(result, tmp_path, split_series=True)
    bundle = json.loads((tmp_path / "prevalence_bundle.json").read_text(encoding="utf-8"))
    assert bundle["series"] is None
    assert set(bundle["series_files"]) == {"fatigue", "any_symptom"}
    n = 0
    for fam, info in bundle["series_files"].items():
        part = json.loads((tmp_path / info["file"]).read_text(encoding="utf-8"))
        assert part["outcome_family"] == fam and len(part["series"]) == info["n_series"]
        assert all(s["outcome_family"] == fam for s in part["series"])
        n += info["n_series"]
    assert n == len(result["bundle"]["series"])
    # back to one file: the split files are removed
    ps.write_bundle(result, tmp_path)
    assert not list(tmp_path.glob("series_*.json"))
    assert json.loads((tmp_path / "prevalence_bundle.json").read_text(encoding="utf-8"))["series"]


def test_search_summary(tmp_path):
    (tmp_path / "search_raw.csv").write_text(
        "doi,pmid,title,source_api,source_query\n10.1/a,,t,pubmed,q\n10.1/a,,t,openalex,q\n"
        "10.1/b,,t,openalex,q\n", encoding="utf-8")
    (tmp_path / "search_dois.csv").write_text("doi,pmid\n10.1/a,\n10.1/b,\n", encoding="utf-8")
    cfg = {**CONFIG, "search": {"pubmed": ["fatigue  AND\n covid"], "openalex_title": ["x", "y"]}}
    out = ps.search_summary(cfg, tmp_path)
    assert out["sources"]["pubmed"] == {"n_queries": 1, "queries": ["fatigue AND covid"]}
    assert out["sources"]["openalex_title"]["n_queries"] == 2
    assert out["n_records_by_api"] == {"openalex": 2, "pubmed": 1}
    assert out["n_records"] == 3 and out["n_unique_dois"] == 2
    meta = _run([_record("10.1/a")], search=out)["bundle"]["metadata"]
    assert meta["search"]["n_unique_dois"] == 2


def _reselect(candidates):
    """The dashboard's re-selection (repool.ts): lowest pk per paper, then per
    cohort the largest n, latest year, smallest paper id."""
    per_paper = {}
    for c in candidates:
        if c["paper_id"] not in per_paper or c["pk"] < per_paper[c["paper_id"]]["pk"]:
            per_paper[c["paper_id"]] = c
    per_cohort = {}
    for c in per_paper.values():
        prev = per_cohort.get(c["cohort_id"])
        if prev is None or (-(c.get("n") or 0), -(c.get("year") or 0), c["paper_id"]) < \
                (-(prev.get("n") or 0), -(prev.get("year") or 0), prev["paper_id"]):
            per_cohort[c["cohort_id"]] = c
    return sorted(c["row_id"] for c in per_cohort.values())


def test_pool_candidates_reproduce_the_choice_on_any_age_subset():
    """Filtering a pool's candidates by age and re-selecting by ``pk`` gives the
    same studies and the same pooled value as running the synthesis on the
    filtered candidates: what the dashboard's age filter relies on."""
    import itertools
    import random
    rng = random.Random(7)
    ages = ("children", "adults", "older_adults", "mixed")
    cands = []
    for i in range(40):
        paper, cohort = f"10.1/p{i // 2}", f"c{i // 4}"
        cands.append({"paper_id": paper, "cohort_id": cohort, "row_id": f"{paper}#E{i}",
                      "source": rng.choice(["reported_adjusted", "reported_crude", "derived_pair"]),
                      "subset": rng.random() < 0.2, "outcome_family": "fatigue",
                      "canonical_symptom": rng.choice(["fatigue", "tiredness"]),
                      "symptom_qualifier": None, "n": rng.choice([100, 200, 300]),
                      "time_days": rng.choice([90, 180]), "year": rng.choice([2021, 2022]),
                      "value": rng.uniform(0, 20), "y": rng.uniform(0, 20),
                      "se": rng.uniform(1, 4), "age_group": rng.choice(ages)})
    opts = ps.SynthesisOptions()
    full = ps.summarise_pool(cands, opts, "identity")
    by_row = {c["row_id"]: c for c in full["candidates"]}
    for r in range(1, len(ages) + 1):
        for keep in itertools.combinations(ages, r):
            direct = ps.summarise_pool([c for c in cands if c["age_group"] in keep], opts, "identity")
            again = _reselect([c for c in by_row.values() if c["age_group"] in keep])
            assert again == sorted(s["row_id"] for s in direct["studies"]), keep
