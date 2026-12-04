"""steps/verify_prevalence.py: entry selection, applying verdicts, resume.

The reviewer call is stubbed; nothing here reaches a model.
"""
import importlib.util
import json
import sys
from pathlib import Path

import pytest
import yaml

from ber_core import claude_cli
from ber_core.claude_cli import ClaudeResponse
from ber_core.extraction_inputs import InputBatch, ExtractionInputs

ROOT = Path(__file__).resolve().parents[1]


def _load():
    spec = importlib.util.spec_from_file_location(
        "verify_prevalence_under_test", ROOT / "steps" / "verify_prevalence.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def vp(monkeypatch):
    mod = _load()
    monkeypatch.setattr(mod, "emit_run_summary", lambda *a, **k: None)
    claude_cli._AUTH_LATCH.clear()
    yield mod
    claude_cli._AUTH_LATCH.clear()


CFG = {
    "topic": {"name": "Post-viral symptoms"},
    "prevalence": {
        "exposure_categories": ["covid_19", "none"],
        "comparator_types": ["uninfected_population"],
        "outcome_domains": ["fatigue", "any_symptom", "cough", "sleep"],
        "verify": {"audit_fraction": 0.0},
    },
}

TEXT = ("Results. At 6 months, 40 of 200 infected participants (20.0%) reported "
        "fatigue, compared with 10 of 200 controls (5.0%). Cough was reported by "
        "12 of 200 infected participants (6.0%) at 6 months. Poor sleep affected "
        "30 of 200 infected participants (15.0%) at 12 months.")


def _tp(months):
    return {"value": months, "unit": "months", "time_zero": "infection_or_positive_test"}


def _est(eid, gid, domain, k, n, pct, quote, conf=0.95, months=6):
    return {"estimate_id": eid, "group_id": gid, "outcome_label": domain,
            "outcome_domain": domain, "definition_class": "single_symptom_report",
            "estimand": "point_prevalence", "subgroup_stratifier": "none",
            "value_source": "verbatim", "baseline_handling": "not_stated",
            "conditional_on_outcome": False, "time_point": _tp(months),
            "numerator": k, "denominator": n, "denominator_basis": "assessed_at_time_point",
            "percent": pct, "percent_type": "crude", "quote": quote,
            "location": "Results", "confidence": conf,
            "confidence_note": None if conf >= 0.9 else "unsure"}


def _record(pid="10.1/p1"):
    return {
        "paper_id": pid, "_status": "ok", "_text_source": "md",
        "eligibility": {"reports_prevalence": True, "ineligible_reason": None},
        "groups": [
            {"group_id": "G1", "role": "exposed", "exposure": "covid_19",
             "acute_severity": "mixed", "label": "infected"},
            {"group_id": "G2", "role": "comparator", "exposure": "none",
             "acute_severity": "not_applicable", "comparator_type": "uninfected_population",
             "label": "controls"},
        ],
        "estimates": [
            _est("E1", "G1", "fatigue", 40, 200, 20.0, "40 of 200 infected participants (20.0%)"),
            _est("E2", "G2", "cough", 10, 200, 5.0, "10 of 200 controls (5.0%)"),
            _est("E3", "G1", "cough", 12, 200, 6.0, "12 of 200 infected participants (6.0%)",
                 conf=0.7),
            _est("E4", "G1", "sleep", 30, 200, 15.0,
                 "30 of 200 infected participants (15.0%) at 12 months", months=6),
            _est("E5", "G1", "sleep", 1, 2, 50.0, "a sleep figure", conf=0.99),
        ],
        "contrasts": [{"contrast_id": "C1", "exposed_group_id": "G1",
                       "comparator_group_id": "G2", "outcome_domain": "fatigue",
                       "measure": "risk_difference", "value": 15.0, "time_point": _tp(6),
                       "quote": "20.0% vs 5.0%", "confidence": 0.95}],
        "_validation": {"errors": 1, "warnings": 1, "issues": [
            {"path": "estimates[4]", "code": "quote_not_found", "severity": "error", "detail": ""},
            {"path": "estimates[3].time_point", "code": "x", "severity": "warning", "detail": ""},
            {"path": "groups[0]", "code": "y", "severity": "error", "detail": ""},
        ]},
    }


ADDED_G2_FATIGUE = dict(
    _est(None, "G2", "fatigue", 10, 200, 5.0, "compared with 10 of 200 controls (5.0%)"),
    reason="control-group fatigue was not extracted")
del ADDED_G2_FATIGUE["estimate_id"]


# --- selection -----------------------------------------------------------------------

def test_selection_reasons(vp):
    settings = vp.verify_settings(CFG)
    sel = vp.select_items(_record(), settings)
    flags = {i["check_id"]: i["flags"] for i in sel["entries"]}
    assert any(f.startswith("headline_domain:fatigue") for f in flags["estimates[0]"])
    assert "comparator_group" in flags["estimates[1]"]
    assert any(f.startswith("low_confidence") for f in flags["estimates[2]"])
    assert any(f.startswith("validator_warning:x") for f in flags["estimates[3]"])
    assert any(f.startswith("validator_error:quote_not_found") for f in flags["estimates[4]"])
    assert "contrast" in flags["contrasts[0]"]
    assert sel["eligibility"] is False
    assert not any(i["audit"] for i in sel["entries"])


def test_unflagged_entries_only_by_seeded_audit(vp):
    rec = _record()
    rec["estimates"] = [_est(f"E{i}", "G1", "cough", 1, 10, 10.0, "q") for i in range(200)]
    rec["contrasts"] = []
    rec["_validation"] = {}
    none = vp.select_items(rec, vp.verify_settings(CFG))
    assert none["entries"] == []
    cfg = {**CFG, "prevalence": {**CFG["prevalence"], "verify": {"audit_fraction": 0.2}}}
    a = vp.select_items(rec, vp.verify_settings(cfg))
    b = vp.select_items(rec, vp.verify_settings(cfg))
    assert a == b                       # seeded: the same sample every run
    assert 15 <= len(a["entries"]) <= 70
    assert all(i["audit"] and i["flags"] == [] for i in a["entries"])
    everything = {**CFG, "prevalence": {**CFG["prevalence"], "verify": {"audit_fraction": 1.0}}}
    assert len(vp.select_items(rec, vp.verify_settings(everything))["entries"]) == 200


def test_ineligible_paper_selects_eligibility(vp):
    rec = {"paper_id": "x", "_status": "ineligible",
           "eligibility": {"reports_prevalence": False, "ineligible_reason": "modelling_only"},
           "groups": [], "estimates": [], "contrasts": []}
    sel = vp.select_items(rec, vp.verify_settings(CFG))
    assert sel == {"entries": [], "eligibility": True}


# --- applying verdicts ------------------------------------------------------------------

def _apply(vp, verdicts, record=None, eligibility=None):
    record = record or _record()
    sel = vp.select_items(record, vp.verify_settings(CFG))
    out = vp.apply_verdicts(record, sel, {"entries": verdicts, "eligibility": eligibility},
                            "opus", TEXT, None, CFG)
    return record, out


def test_confirm_correct_remove(vp):
    original, out = _apply(vp, [
        {"check_id": "estimates[0]", "verdict": "confirmed", "reason": "matches"},
        {"check_id": "estimates[3]", "verdict": "corrected", "reason": "time is 12 months",
         "corrections": {"time_point": {"value": 12}},
         "quote": "Poor sleep affected 30 of 200 infected participants (15.0%) at 12 months"},
        {"check_id": "estimates[4]", "verdict": "removed", "reason": "not in the text"},
        {"check_id": "estimates[1]", "verdict": "corrected", "reason": "it is fatigue",
         "corrections": {"outcome_domain": "fatigue", "estimate_id": "E99"},
         "quote": "compared with 10 of 200 controls (5.0%)"},
    ])
    ests = {e["estimate_id"]: e for e in out["estimates"]}
    assert ests["E1"]["verification"]["status"] == "confirmed"
    assert ests["E1"]["verification"]["model"] == "opus"
    e4 = ests["E4"]
    assert e4["time_point"]["value"] == 12 and e4["time_point"]["unit"] == "months"
    assert e4["verification"]["status"] == "corrected"
    assert e4["verification"]["original"]["time_point"]["value"] == 6
    assert e4["quote"].startswith("Poor sleep")
    assert "E5" not in ests
    removed = out["_verification"]["removed_entries"]
    assert [r["entry"]["estimate_id"] for r in removed] == ["E5"]
    # The id is frozen; the allowed field is applied.
    e2 = ests["E2"]
    assert e2["outcome_domain"] == "fatigue" and "rejected_fields" in e2["verification"]
    # Entries the reviewer did not answer are uncertain, never silently confirmed.
    assert ests["E3"]["verification"]["status"] == "uncertain"
    assert out["contrasts"][0]["verification"]["status"] == "uncertain"
    assert out["_verification"]["missing_verdicts"] == 2
    assert out["_verification"]["counts"] == {
        "confirmed": 1, "corrected": 2, "removed": 1, "uncertain": 2}
    # The input record is untouched.
    assert len(original["estimates"]) == 5 and "verification" not in original["estimates"][0]


def test_correction_needs_a_verbatim_quote(vp):
    _, out = _apply(vp, [
        {"check_id": "estimates[2]", "verdict": "corrected", "corrections": {"numerator": 13},
         "quote": "13 of 200 infected participants had a cough"},
        {"check_id": "estimates[0]", "verdict": "corrected", "corrections": {"percent": 21}},
    ])
    e3 = next(e for e in out["estimates"] if e["estimate_id"] == "E3")
    assert e3["numerator"] == 12
    assert e3["verification"]["status"] == "uncertain"
    assert "not found" in e3["verification"]["correction_rejected"]
    assert e3["verification"]["proposed_corrections"] == {"numerator": 13}
    e1 = next(e for e in out["estimates"] if e["estimate_id"] == "E1")
    assert e1["percent"] == 20.0 and e1["verification"]["status"] == "uncertain"


def test_unknown_group_correction_rejected(vp):
    _, out = _apply(vp, [
        {"check_id": "estimates[0]", "verdict": "corrected", "corrections": {"group_id": "G9"},
         "quote": "40 of 200 infected participants (20.0%)"},
    ])
    e1 = out["estimates"][0]
    assert e1["group_id"] == "G1" and e1["verification"]["status"] == "uncertain"


def test_correction_outside_the_schema_rejected(vp):
    _, out = _apply(vp, [
        {"check_id": "estimates[0]", "verdict": "corrected",
         "corrections": {"time_point": {"time_zero": "diagnosis"}},
         "quote": "40 of 200 infected participants (20.0%)"},
    ])
    e1 = out["estimates"][0]
    assert e1["time_point"]["time_zero"] == "infection_or_positive_test"
    assert e1["verification"]["status"] == "uncertain"
    assert "unknown_label" in e1["verification"]["correction_rejected"]


def test_quote_only_fix_is_not_a_data_error(vp):
    _, out = _apply(vp, [
        {"check_id": "estimates[0]", "verdict": "corrected", "corrections": {},
         "quote": "At 6 months, 40 of 200 infected participants (20.0%) reported fatigue"},
        {"check_id": "estimates[2]", "verdict": "corrected", "corrections": {"numerator": 12},
         "quote": "12 of 200 infected participants (6.0%)"},  # changes nothing
    ])
    e1 = out["estimates"][0]
    assert e1["verification"]["status"] == "corrected"
    assert e1["verification"]["substantive"] is False
    assert e1["quote"].startswith("At 6 months")
    assert out["_verification"]["counts"]["corrected_provenance_only"] == 1
    assert out["estimates"][2]["verification"]["status"] == "uncertain"
    summary = vp.summarize([out])
    assert "0/1" in vp._rate({"corrected": 1, "corrected_provenance_only": 1})
    assert summary["overall"]["corrected_provenance_only"] == 1


def test_eligibility_overturned_needs_quote(vp):
    rec = {"paper_id": "x", "_status": "ineligible",
           "eligibility": {"reports_prevalence": False, "ineligible_reason": "other"},
           "groups": [], "estimates": [], "contrasts": []}
    _, out = _apply(vp, [], record=rec, eligibility={
        "verdict": "corrected", "reports_prevalence": True, "reason": "it does report",
        "quote": "40 of 200 infected participants (20.0%) reported fatigue"})
    assert out["eligibility"]["reports_prevalence"] is True
    assert out["_verification"]["eligibility"]["needs_reextraction"] is True
    _, out = _apply(vp, [], record=rec, eligibility={
        "verdict": "corrected", "reports_prevalence": True, "quote": "made up"})
    assert out["eligibility"]["reports_prevalence"] is False
    assert out["_verification"]["eligibility"]["status"] == "uncertain"


def test_render_prompt_does_not_touch_paper_braces(vp):
    out = vp.render_prompt("A {full_text} B {groups_json}",
                           {"full_text": "x {groups_json} {y}", "groups_json": "[]"})
    assert out == "A x {groups_json} {y} B []"


def test_choose_batches_long_paper(vp):
    batches = [InputBatch("b1", "main", "intro " * 100), InputBatch("b2", "main", "x" * 600),
               InputBatch("b3", "main", "filler " * 50 + TEXT)]
    entries = [{"quote": "Cough was reported by 12 of 200 infected participants"}]
    chosen, note = vp.choose_batches(batches, entries, max_chars=1500)
    assert [b.batch_id for b in chosen] == ["b1", "b3"]
    assert "omitted" in note
    chosen, _ = vp.choose_batches(batches, entries, max_chars=10**6)
    assert len(chosen) == 3


# --- main: end to end with resume -----------------------------------------------------------

def _setup_run(vp, tmp_path, monkeypatch, calls):
    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(yaml.safe_dump(CFG), encoding="utf-8")
    inp = tmp_path / "in.jsonl"
    recs = [_record("10.1/p1"), _record("10.1/p2"),
            {"paper_id": "10.1/p3", "_status": "no_text"}]
    inp.write_text("".join(json.dumps(r) + "\n" for r in recs), encoding="utf-8")
    monkeypatch.setattr(vp, "project_paths", lambda cfg: {
        "project_dir": tmp_path, "data_dir": tmp_path, "slug": "t"})
    monkeypatch.setattr(vp.paper_store, "discover_project_papers", lambda *a, **k: [
        type("R", (), {"paper_id": p})() for p in ("10.1/p1", "10.1/p2")])
    monkeypatch.setattr(vp, "paper_inputs", lambda ref, rec, cfg: (
        ExtractionInputs(batches=[InputBatch("source-1-part-1", "main.md", TEXT)]), "md"))

    def fake(prompt, model, identifier, **kw):
        assert "Poor sleep affected" in prompt
        if "COMPLETENESS" in prompt:
            calls.append((identifier, model, "complete"))
            # The extractor's own rules and schema travel with the request.
            assert "RULES" in prompt and '"estimate_id": "E1"' in prompt
            return ClaudeResponse(text=json.dumps({"added_estimates": [ADDED_G2_FATIGUE],
                                                   "more_missing": False}), cost_usd=0.5)
        calls.append((identifier, model, "check"))
        assert "\"check_id\"" in prompt
        verdicts = [{"check_id": c, "verdict": "confirmed", "reason": "ok"}
                    for c in ("estimates[0]", "estimates[1]", "estimates[2]",
                              "estimates[3]", "estimates[4]", "contrasts[0]")]
        return ClaudeResponse(text=json.dumps({"eligibility": None, "entries": verdicts}),
                              cost_usd=0.5)
    monkeypatch.setattr(vp, "call_claude", fake)
    return cfg_path, inp


def test_main_runs_and_resumes(vp, tmp_path, monkeypatch):
    calls = []
    cfg_path, inp = _setup_run(vp, tmp_path, monkeypatch, calls)
    out = tmp_path / "out.jsonl"
    # A previous run left an error line for p2: it is redone.
    out.write_text(json.dumps({"paper_id": "10.1/p2",
                               "_verification": {"status": "error"}}) + "\n", encoding="utf-8")
    argv = ["verify_prevalence.py", "--config", str(cfg_path), "--input", str(inp),
            "--output", str(out), "--workers", "2"]
    monkeypatch.setattr(sys, "argv", argv)
    assert vp.main() == 0
    assert sorted(c[0] for c in calls if c[2] == "check") == ["10.1/p1", "10.1/p2"]
    assert sorted(c[0] for c in calls if c[2] == "complete") == ["10.1/p1", "10.1/p2"]
    rows = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    assert [r["paper_id"] for r in rows] == ["10.1/p1", "10.1/p2", "10.1/p3"]
    assert rows[0]["_verification"]["status"] == "verified"
    assert rows[0]["_verification"]["counts"] == {"confirmed": 6}
    assert rows[0]["_verification"]["text_matches_extraction"] is False  # no manifest
    assert "validation" in rows[0]["_verification"]
    assert rows[2]["_verification"]["status"] == "skipped"
    added = [e for e in rows[0]["estimates"] if (e.get("verification") or {}).get("status") == "added"]
    assert len(added) == 1 and added[0]["group_id"] == "G2" and added[0]["estimate_id"] == "E6"
    assert rows[0]["_verification"]["completeness"]["added_estimates"] == 1
    # The provider is scoped, never written to the process environment.
    assert calls[0][1] == "opus"

    calls.clear()
    assert vp.main() == 0
    assert calls == []
    assert len(out.read_text(encoding="utf-8").splitlines()) == 3


def test_max_calls_is_a_hard_cap_and_the_cut_paper_is_redone(vp, tmp_path, monkeypatch):
    calls = []
    cfg_path, inp = _setup_run(vp, tmp_path, monkeypatch, calls)
    out = tmp_path / "out.jsonl"
    # Each paper takes two calls (check + completeness): three calls finish p1
    # and cut p2 off after its check.
    argv = ["verify_prevalence.py", "--config", str(cfg_path), "--input", str(inp),
            "--output", str(out), "--workers", "1", "--max-calls", "3"]
    monkeypatch.setattr(sys, "argv", argv)
    assert vp.main() == 0
    assert len(calls) == 3
    done = {json.loads(line)["paper_id"]: json.loads(line)["_verification"]["status"]
            for line in out.read_text(encoding="utf-8").splitlines()}
    assert done.get("10.1/p1") == "verified" and "10.1/p2" not in done

    calls.clear()
    monkeypatch.setattr(sys, "argv", argv[:-2])
    assert vp.main() == 0
    assert sorted(c[2] for c in calls) == ["check", "complete"]  # p2, in full
    assert all(c[0] == "10.1/p2" for c in calls)


def test_completeness_only_on_records_verified_without_it(vp, tmp_path, monkeypatch):
    calls = []
    cfg_path, inp = _setup_run(vp, tmp_path, monkeypatch, calls)
    out = tmp_path / "out.jsonl"
    base = ["v", "--config", str(cfg_path), "--input", str(inp), "--output", str(out)]
    monkeypatch.setattr(sys, "argv", base + ["--completeness", "off"])
    assert vp.main() == 0
    assert {c[2] for c in calls} == {"check"}
    calls.clear()
    monkeypatch.setattr(sys, "argv", base)
    assert vp.main() == 0
    # Only the completeness pass ran; the paid-for verdicts are kept.
    assert sorted(c[2] for c in calls) == ["complete", "complete"]
    rows = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 3
    assert rows[0]["_verification"]["counts"] == {"confirmed": 6}
    assert rows[0]["_verification"]["completeness"]["added_estimates"] == 1
    assert rows[0]["_verification"]["_cost"] == 1.0
    calls.clear()
    assert vp.main() == 0
    assert calls == []


def test_needs_completeness(vp):
    settings = vp.verify_settings(CFG)
    rec = _record()
    rec["contrasts"] = []
    reasons = vp.needs_completeness(rec, settings)
    assert {"validator_errors", "has_comparator_group", "comparator_without_contrasts",
            "comparator_without_headline_estimates"} <= set(reasons)
    plain = {"eligibility": {"reports_prevalence": True}, "_validation": {"errors": 0},
             "groups": [{"group_id": "G1", "role": "exposed"}],
             "estimates": [_est("E1", "G1", "fatigue", 1, 2, 50.0, "q")]}
    assert vp.needs_completeness(plain, settings) == []
    assert vp.needs_completeness(plain, {**settings, "completeness": "all"}) == ["mode_all"]
    empty = {**plain, "estimates": []}
    assert vp.needs_completeness(empty, settings) == ["no_entries"]
    assert vp.needs_completeness(rec, {**settings, "completeness": "off"}) == []
    inel = {**rec, "eligibility": {"reports_prevalence": False}}
    assert vp.needs_completeness(inel, settings) == []


def test_apply_completeness(vp):
    settings = vp.verify_settings(CFG)
    rec = _record()
    rec["contrasts"][0]["time_point"] = {"value": None, "unit": "months",
                                         "time_zero": "infection_or_positive_test"}
    new_group = {"group_id": "N1", "label": "household contacts", "role": "comparator",
                 "exposure": "none", "acute_severity": "not_applicable",
                 "comparator_type": "uninfected_population"}
    response = {
        "new_groups": [new_group, {"group_id": "N2", "role": "nonsense"}],
        "added_estimates": [
            ADDED_G2_FATIGUE,
            dict(ADDED_G2_FATIGUE, outcome_label="tiredness"),            # duplicate
            dict(ADDED_G2_FATIGUE, outcome_domain="cough"),               # not requested
            dict(ADDED_G2_FATIGUE, group_id="N1", numerator=3, percent=1.5,
                 quote="made-up sentence with 3 people (1.5%)"),          # quote not in text
            dict(ADDED_G2_FATIGUE, group_id="N9", numerator=7, percent=3.5),  # unknown group
        ],
        "time_point_fixes": [
            {"check_id": "contrasts[0]", "time_point": {"value": 6},
             "quote": "At 6 months, 40 of 200 infected participants (20.0%) reported fatigue",
             "reason": "stated in Results"},
            {"check_id": "estimates[0]", "time_point": {"value": 9},
             "quote": "At 6 months, 40 of 200 infected participants"},       # has a time
        ],
    }
    log = vp.apply_completeness(rec, response, CFG, settings, "opus", TEXT, None)
    assert log["added_groups"] == 1 and rec["groups"][-1]["group_id"] == "G3"
    assert log["added_estimates"] == 1
    added = rec["estimates"][-1]
    assert added["estimate_id"] == "E6" and added["verification"]["status"] == "added"
    reasons = sorted(r["errors"][0].split(":")[0] for r in log["rejected"])
    assert reasons == ["domain_not_requested", "duplicate", "missing_value",
                       "quote_not_found", "unknown_group.group_id"]
    assert log["time_points_filled"] == 1
    con = rec["contrasts"][0]
    assert con["time_point"]["value"] == 6
    assert con["verification"]["status"] == "corrected"
    assert con["verification"]["original"]["time_point"]["value"] is None
    assert rec["estimates"][0]["time_point"]["value"] == 6


def test_extraction_rules_cut_from_pass2_prompt(vp):
    rules, schema = vp.extraction_rules(CFG)
    assert rules.startswith("RULES") and "CONTRASTS" in rules
    assert '"estimate_id": "E1"' in schema and '"contrast_id": "C1"' in schema
    assert "{{" not in schema


def test_main_scopes_provider_without_touching_environ(vp, tmp_path, monkeypatch):
    calls, seen = [], []
    cfg_path, inp = _setup_run(vp, tmp_path, monkeypatch, calls)
    inner = vp.call_claude

    def spy(*a, **k):
        seen.append(claude_cli.effective_provider())
        return inner(*a, **k)
    monkeypatch.setattr(vp, "call_claude", spy)
    monkeypatch.setenv("BER_LLM_PROVIDER", "codex_cli")
    monkeypatch.delenv("BER_MANAGED_RUN", raising=False)
    monkeypatch.setattr(sys, "argv", ["v", "--config", str(cfg_path), "--input", str(inp),
                                      "--output", str(tmp_path / "o.jsonl")])
    assert vp.main() == 0
    assert seen and set(seen) == {"claude_cli"}
    import os
    assert os.environ["BER_LLM_PROVIDER"] == "codex_cli"


def test_halted_run_writes_nothing_and_exits_2(vp, tmp_path, monkeypatch):
    calls = []
    cfg_path, inp = _setup_run(vp, tmp_path, monkeypatch, calls)

    def dead(prompt, model, identifier, **kw):
        claude_cli._latch_auth_failure(identifier, "Invalid API key")
        return ClaudeResponse()
    monkeypatch.setattr(vp, "call_claude", dead)
    out = tmp_path / "o.jsonl"
    monkeypatch.setattr(sys, "argv", ["v", "--config", str(cfg_path), "--input", str(inp),
                                      "--output", str(out), "--workers", "1"])
    with pytest.raises(SystemExit) as exc:
        vp.main()
    assert exc.value.code == 2
    rows = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    assert all(r["_verification"]["status"] == "skipped" for r in rows)


def test_prompt_states_the_scope_as_its_own_rule(vp):
    """The scope text lists what is IN scope first; it must never be rendered
    after "outside the review's scope", where it reads as a list of exclusions."""
    template = (ROOT / "prompts" / "verify_prevalence.txt").read_text(encoding="utf-8")
    assert "outside the review's scope ({outcome_scope})" not in template
    # In scope is not enough: background conditions and within-group splits go.
    assert "not an outcome measured after the exposure" in template
    assert "Being in scope does not make an entry valid" in template
    cfg = {**CFG, "prevalence": {**CFG["prevalence"],
                                 "outcome_scope": "symptoms people report. Out of scope: death."}}
    prompt = vp.build_prompt(template, cfg, _record(), [], False, TEXT, "")
    assert "OUTCOME SCOPE" in prompt and "<<<\nsymptoms people report. Out of scope: death.\n>>>" in prompt


def test_recheck_scope_restores_and_reremoves(vp, tmp_path, monkeypatch):
    calls = []
    cfg_path, inp = _setup_run(vp, tmp_path, monkeypatch, calls)
    out = tmp_path / "out.jsonl"
    argv = ["verify_prevalence.py", "--config", str(cfg_path), "--input", str(inp),
            "--output", str(out), "--workers", "1", "--completeness", "off"]
    monkeypatch.setattr(sys, "argv", argv)

    # First run: E2 (scope), E3 (scope) and E5 (not in text) are removed.
    def first(prompt, model, identifier, **kw):
        v = {"estimates[1]": ("removed", "a symptom-scale threshold is out of scope"),
             "estimates[2]": ("removed", "outside the review's scope"),
             "estimates[4]": ("removed", "the number is not in the text")}
        verdicts = [{"check_id": c, "verdict": v.get(c, ("confirmed",))[0],
                     "reason": v.get(c, ("", "ok"))[1]}
                    for c in ("estimates[0]", "estimates[1]", "estimates[2]",
                              "estimates[3]", "estimates[4]", "contrasts[0]")]
        return ClaudeResponse(text=json.dumps({"entries": verdicts}), cost_usd=0.5)
    monkeypatch.setattr(vp, "call_claude", first)
    assert vp.main() == 0
    before = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    assert before[0]["_verification"]["counts"]["removed"] == 3
    assert len(vp.scope_removals(before[0])) == 2

    # Recheck: only the two scope removals are sent; E2 is kept, E3 removed again.
    seen, labels = [], {}

    def second(prompt, model, identifier, **kw):
        seen.append(identifier)
        ids = json.loads(prompt.split("Entries to check (each has a `check_id`; answer every one):\n", 1)[1]
                         .split("\n\nReturn this JSON object", 1)[0])
        labels.update({e["entry"]["estimate_id"]: e["check_id"] for e in ids})
        assert sorted(labels) == ["E2", "E3"]
        return ClaudeResponse(text=json.dumps({"entries": [
            {"check_id": labels["E2"], "verdict": "confirmed", "reason": "in scope"},
            {"check_id": labels["E3"], "verdict": "removed", "reason": "duplicate of E1"},
        ]}), cost_usd=0.25)
    monkeypatch.setattr(vp, "call_claude", second)
    monkeypatch.setattr(sys, "argv", argv + ["--recheck-scope"])
    assert vp.main() == 0
    assert sorted(seen) == ["10.1/p1", "10.1/p2"]
    rows = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    v = rows[0]["_verification"]
    ests = {e["estimate_id"]: e for e in rows[0]["estimates"]}
    assert "E2" in ests and "_recheck" not in ests["E2"]
    assert ests["E2"]["verification"]["status"] == "confirmed"
    assert ests["E2"]["verification"]["previous"]["status"] == "removed"
    assert sorted(r["entry"]["estimate_id"] for r in v["removed_entries"]) == ["E3", "E5"]
    assert v["counts"] == {"confirmed": 4, "removed": 2}
    assert v["scope_recheck"]["n_rechecked"] == 2
    assert v["_cost"] == pytest.approx(0.75)
    assert sorted(labels) == ["E2", "E3"] and labels["E2"] == "E2"  # own id, not a position
    # The new removal's reason is no longer about scope: nothing left to recheck.
    seen.clear()
    assert vp.main() == 0
    assert seen == []


def test_recheck_renames_an_id_the_completeness_pass_reused(vp, tmp_path, monkeypatch):
    record = _record()
    removed = record["estimates"].pop(1)  # E2, removed earlier as out of scope
    removed["verification"] = {"status": "removed", "reason": "out of scope", "flags": ["x"]}
    record["estimates"].append(dict(record["estimates"][0], estimate_id="E2"))  # added later
    record["_verification"] = {"status": "verified", "counts": {"removed": 1},
                               "removed_entries": [{"kind": "estimates", "entry": removed}]}
    monkeypatch.setattr(vp, "paper_inputs", lambda ref, rec, cfg: (
        ExtractionInputs(batches=[InputBatch("source-1-part-1", "main.md", TEXT)]), "md"))
    sent = []

    def fake(prompt, model, identifier, **kw):
        body = prompt.split("answer every one):\n", 1)[1].split("\n\nReturn this JSON object", 1)[0]
        sent.extend(json.loads(body))
        return ClaudeResponse(text=json.dumps({"entries": [
            {"check_id": sent[0]["check_id"], "verdict": "confirmed", "reason": "ok"}]}))
    monkeypatch.setattr(vp, "call_claude", fake)
    out = vp.recheck_scope_one(record, object(), CFG, vp.verify_settings(CFG),
                               (ROOT / "prompts" / "verify_prevalence.txt").read_text(encoding="utf-8"),
                               "sonnet", 1, 1)
    assert sent[0]["check_id"] == sent[0]["entry"]["estimate_id"] != "E2"
    ids = [e["estimate_id"] for e in out["estimates"]]
    assert len(ids) == len(set(ids))
    restored = next(e for e in out["estimates"] if "previous" in (e.get("verification") or {}))
    assert restored["verification"]["status"] == "confirmed"
    assert restored["verification"]["previous"]["id"] == "E2"
