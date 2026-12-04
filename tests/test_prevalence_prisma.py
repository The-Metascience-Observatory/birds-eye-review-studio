"""Screening flow for prevalence reviews (ber_core.prevalence_prisma)."""
import csv
import json

from ber_core import paper_store
from ber_core import prevalence_prisma as pp


def _csv(path, header, rows):
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


def _paper(root, doi, *files):
    folder = root / "Original_Research" / doi.replace("/", "--")
    folder.mkdir(parents=True)
    for name in files:
        (folder / name.replace("STEM", folder.name)).write_text("x", encoding="utf-8")
    return folder


def _record(doi, status="ok", prevalence=True, reason=None, selected=False):
    return {"paper_id": doi, "_status": status,
            "eligibility": {"reports_prevalence": prevalence, "ineligible_reason": reason},
            "study": {"selected_for_symptoms": selected}}


def _project(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    papers = tmp_path / "papers"
    # 8 search rows: one without a DOI, one duplicate -> 6 unique.
    _csv(data / "search_raw.csv", ["doi", "source_api"], [
        ["10.1000/a", "pubmed"], ["10.1000/a", "openalex"], ["10.1000/b", "openalex"],
        ["10.1000/c", "openalex"], ["10.1000/d", "openalex"], ["10.1000/e", "openalex"],
        ["10.1000/f", "openalex"], ["", "openalex"]])
    _csv(data / "search_dois.csv", ["doi"], [[d] for d in "abcdef"])
    with open(data / "search_dois.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["doi"])
        w.writerows([[f"10.1000/{d}"] for d in "abcdef"])
    _csv(data / "prevalence_screening.csv", ["doi", "decision", "stage", "text_source"], [
        ["10.1000/a", "include", "model", "abstract"],   # assessed, eligible, verified
        ["10.1000/b", "maybe", "model", "title"],        # assessed, ineligible
        ["10.1000/c", "include", "model", "abstract"],   # conference abstract
        ["10.1000/d", "include", "model", "abstract"],   # PDF awaiting conversion
        ["10.1000/e", "exclude", "pregate", "title"],
        ["10.1000/f", "exclude", "model", "abstract"]])
    (data / "user_exclusions.json").write_text(json.dumps(
        {"10.1000/c": "conference abstract, no full report"}), encoding="utf-8")
    index = {
        paper_store.norm_doi("10.1000/a"): _paper(papers, "10.1000/a", "body.md"),
        paper_store.norm_doi("10.1000/b"): _paper(papers, "10.1000/b", "STEM.xml"),
        paper_store.norm_doi("10.1000/d"): _paper(papers, "10.1000/d", "STEM.pdf"),
    }
    with open(data / "prevalence_extractions.jsonl", "w", encoding="utf-8") as f:
        for rec in (_record("10.1000/a", prevalence=False, reason="other"),  # overridden below
                    _record("10.1000/b", "ineligible", False, "no_eligible_time_point"),
                    _record("10.9999/landmark")):  # added by hand, outside the search
            f.write(json.dumps(rec) + "\n")
    verified = _record("10.1000/a")
    verified["_verification"] = {"status": "verified"}
    (data / "prevalence_verified.jsonl").write_text(json.dumps(verified) + "\n", encoding="utf-8")
    return data, index


def test_flow_counts_every_stage_and_closes(tmp_path):
    data, index = _project(tmp_path)
    flow = pp.build_flow(tmp_path, data, {}, index=index,
                         synthesis_meta={"n_papers_usable": 1, "n_cohorts": 1},
                         synthesis_papers={"10.1000/a"})
    assert pp.check_flow(flow) == []
    i, s, r, e, inc = (flow[k] for k in
                       ("identification", "screening", "retrieval", "eligibility", "included"))
    assert (i["n_records"], i["n_without_doi"], i["n_duplicates"], i["n_unique"]) == (8, 1, 1, 6)
    assert i["n_other_methods"] == 1
    assert (s["n_excluded_keyword_gate"], s["n_excluded_ai_screen"], s["n_passed"]) == (1, 1, 4)
    assert s["n_screened_on_title_only"] == 1  # the gate's title-only row is not counted
    assert r["excluded_no_full_report"] == [
        {"code": "conference_abstract", "label": "Conference abstract, no full report", "n": 1}]
    assert (r["n_awaiting_conversion"], r["n_not_retrieved"], r["n_retrieved"]) == (1, 0, 3)
    # The verified record overrides pass 2's "ineligible" for 10.1000/a.
    assert e["excluded"] == [{"code": "no_eligible_time_point",
                              "label": pp.INELIGIBLE_LABELS["no_eligible_time_point"], "n": 1}]
    assert e["n_eligible"] == 2
    # The landmark paper is eligible but synthesis did not read it.
    assert (inc["n_reports"], inc["n_awaiting_verification"], inc["n_cohorts"]) == (1, 1, 1)


def test_reviewer_exclusion_of_an_assessed_paper_counts_at_eligibility(tmp_path):
    data, index = _project(tmp_path)
    (data / "user_exclusions.json").write_text(json.dumps(
        {"10.1000/c": "conference abstract", "10.1000/a": "duplicate report of a cohort"}),
        encoding="utf-8")
    flow = pp.build_flow(tmp_path, data, {}, index=index)
    assert pp.check_flow(flow) == []
    codes = {x["code"]: x["n"] for x in flow["eligibility"]["excluded"]}
    assert codes == {"no_eligible_time_point": 1, "excluded_by_reviewer": 1}


def test_selected_sample_and_unreadable_are_exclusions(tmp_path):
    assert pp.eligibility_outcome(_record("x", selected=True)) == (
        False, "selected_symptomatic_sample")
    assert pp.eligibility_outcome(_record("x", status="no_text")) == (False, "unreadable")
    assert pp.eligibility_outcome(_record("x", "ineligible", False, "null")) == (False, "unstated")
    assert pp.eligibility_outcome(_record("x")) == (True, None)


def test_diagram_shape_marks_pending_branches(tmp_path):
    data, index = _project(tmp_path)
    flow = pp.build_flow(tmp_path, data, {}, index=index,
                         synthesis_meta={"n_cohorts": 1}, synthesis_papers={"10.1000/a"})
    spine = [s["n"] for s in flow["main_flow"]]
    assert spine == [8, 6, 5, 3, 3, 2, 1]
    by_label = {b["label"]: b for b in flow["exclusions"]}
    assert by_label["PDF awaiting conversion to text"]["pending"] is True
    assert by_label["Not yet verified"]["pending"] is True
    assert "pending" not in by_label["Excluded at full-text assessment"]
    assert by_label["No full report exists"]["details"] == ["Conference abstract, no full report: 1"]
    # Branches leave the stage box they apply to (1-indexed).
    assert by_label["Records without a DOI"]["from_step"] == 1
    assert by_label["Excluded at full-text assessment"]["from_step"] == 5


def test_papers_the_design_filter_sets_aside_are_exclusions_not_pending(tmp_path):
    data, index = _project(tmp_path)
    # d now has readable text but was never staged: the design check found no
    # comparison group, so prevalence.stage_filter set it aside.
    (index[paper_store.norm_doi("10.1000/d")] / "body.md").write_text("x", encoding="utf-8")
    (data / "prevalence_design_check.json").write_text(json.dumps(
        {"10.1000/d": {"has_comparison_group": False, "follow_up": "prospective"}}), encoding="utf-8")
    cfg = {"prevalence": {"stage_filter": "prospective_controlled"}}
    flow = pp.build_flow(tmp_path, data, cfg, index=index,
                         synthesis_meta={"n_papers_usable": 1, "n_cohorts": 1},
                         synthesis_papers={"10.1000/a"})
    assert pp.check_flow(flow) == []
    e = flow["eligibility"]
    assert e["n_set_aside_by_design"] == 1 and e["n_awaiting_assessment"] == 0
    assert e["set_aside_by_design"][0]["code"] == "no_comparison_group"
    branches = pp.to_visualize(flow)["exclusions"]
    aside = next(b for b in branches if b["label"].startswith("Set aside"))
    assert not aside.get("pending")
    # Without the filter the same paper is still waiting to be assessed.
    flow = pp.build_flow(tmp_path, data, {}, index=index)
    assert flow["eligibility"]["n_set_aside_by_design"] == 0
    assert flow["eligibility"]["n_awaiting_assessment"] == 1
