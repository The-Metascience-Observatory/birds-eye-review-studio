# Prevalence bundle (post-infection symptoms)

The data contract between the prevalence-review pipeline and the website page
that shows it. Produced by `steps/synthesize_prevalence.py`
(`ber_core/prevalence_synthesis.py`); the extraction schema it reads is
`prompts/extract_pass2_prevalence.txt` (v3, `ber_core/prevalence.py`).

```
python3 steps/link_prevalence_cohorts.py --config configs/config_post_viral_symptoms.yaml [--gold-dir DIR] [--no-llm]
python3 steps/synthesize_prevalence.py  --config configs/config_post_viral_symptoms.yaml [--gold-dir DIR | --input JSONL] --out-dir DIR
```

`--out-dir` defaults to `projects/<slug>/dashboard/`. It holds three files
(plus one `series_<family>.json` per outcome family with `--split-series`):

| file | what |
|---|---|
| `prevalence_bundle.json` | metadata, pooled results, cohort lines, papers. No quotes: every number carries a `row_id` that finds its quote in the CSVs |
| `estimates.csv` | every extracted estimate (one group x outcome x time point), kept or not, with the reason |
| `contrasts.csv` | every extracted between-group contrast, kept or not, with the reason |

The bundle is compact JSON (no indentation). It is regenerated whole; nothing
in it is edited by hand.

**Split series (large corpora).** `--split-series` (or config
`prevalence.synthesis.split_series: true`) moves the cohort lines out of the
bundle into `series_<family>.json` files (`<family>` is the outcome family,
non-alphanumerics as `_`), each `{"schema", "outcome_family", "series": [...]}`
with the same series objects as below. The bundle then has `series: null` and
`series_files: {<family>: {"file", "n_series", "headline"}}`, so a page can
fetch one family at a time. Without the flag `series` is inline and there is no
`series_files` key; a reader must accept both (`publish_bundle.py` does). Each
run removes `series_*.json` files of the other layout.

## Units and encodings (read first)

| quantity | unit | where |
|---|---|---|
| prevalence / proportion of a group | **percent, 0-100** | `percent`, trajectory pools, series points |
| risk difference (excess) | **percentage points** (exposed minus comparator; positive = more in the exposed group) | pools with `measure: "risk_difference"`, `unit: "percentage_points"` |
| risk / odds / hazard / incidence-rate ratio | plain ratio (1 = no difference), pooled on the log scale and back-transformed | pools with `unit: "ratio"` |
| `proportion` (CSV only) | 0-1 | `estimates.csv` |
| `se` in a pool's `studies` | on the POOL scale: percentage points (differences), log ratio (ratios), logit proportion (trajectories) | do not display it |
| time | `time_days` = days since the infection (`time_zero`), with any `offset_days` already added; `time_months` = `time_days / 30.4375` | everywhere |

**Time bins** (`metadata.time_bins`; a bin is `low_days <= time_days < high_days`):

| id | days | label |
|---|---|---|
| `1m` | 28-59 | ~1 month |
| `2m` | 60-89 | ~2 months |
| `3m` | 90-149 | ~3 months |
| `6m` | 150-269 | ~6 months |
| `12m` | 270-539 | ~12 months |
| `24m` | 540-899 | ~24 months |
| `36m+` | 900 and over | 36+ months |

A point's exact `time_days` is always kept beside its bin; charts should plot
`time_months`, pools are labelled by bin.

## Vocabularies

**`exposure_class`** (from the group's `exposure`): `covid`, `influenza`, `ebv`
(mononucleosis), `other_viral` (RSV/ARI, SARS/MERS, dengue, chikungunya, Ross
River, Ebola, West Nile, viral meningitis, other), `non_viral` (Q fever,
Giardia, Lyme, bacterial pneumonia/sepsis, other), `mixed_infections`,
`unspecified_acute_illness` (acutely ill, tested negative), `non_infectious_illness`,
`none` (uninfected; comparison groups only). The raw `exposure` is also given.

**`severity_class`** (exposed group's acute severity): `non_hospitalised`,
`hospitalised` (includes ICU), `asymptomatic`, `all_severities` (the paper's
group spans severities or did not say), `not_applicable` (comparison groups).
"Community" in the question means `non_hospitalised`; population samples of
everyone who tested positive are `all_severities`.

**`comparator_class`** (what the background is): `uninfected` (uninfected
population, test-negative, seronegative, healthy volunteers),
`other_infection` (a different named infection, or acutely ill but
test-negative), `hospitalised_other_cause`, `pre_infection_self`, `other`.

**`comparator_kind`** (head-to-head only, the other infection): `influenza`,
`other_acute_respiratory` (other ARI / symptomatic test-negative),
`sepsis_or_critical_illness` (sepsis, bacterial pneumonia, hospitalised or
critically ill for another cause), `ebv`, `other_viral`, `non_viral`,
`mixed_infections`.

**`outcome_family`**: the six headline families are `fatigue`, `any_symptom`,
`not_recovered_or_syndrome` (self-rated not recovered, or meets a named
post-infection definition such as WHO post-COVID condition), `mecfs` (meets an
ME/CFS case definition), `cognitive`, `pem` (post-exertional malaise). Every
other `outcome_domain` of the extraction schema is its own family (`dyspnea`,
`smell_or_taste`, `mental_health`, ...). Domain `other` is never pooled.
`headline: true` marks the six.

**`canonical_symptom`** + **`symptom_qualifier`**: the paper's `outcome_label`
normalised by one cheap LLM pass ("tiredness", "fatigue or muscle weakness" ->
`fatigue`; qualifier "FAS >= 22", "ICD-10 R53", "severe"). Without that pass
(`--no-llm`) the canonical symptom is the outcome domain and the qualifier is
null. Always show the paper's own `outcome_label` beside it.

**`estimand_family`** - never pooled together:
`prevalence` (point or period prevalence: has it at time t),
`cumulative_incidence` (a new diagnosis recorded by t; health records),
`duration_at_least` (symptoms that LASTED at least t from onset: not the same
as having them at t), `incidence_rate` (never pooled), and for ratio pools
`time_to_event` (hazard ratios).

Code-based outcomes in health records are never symptom prevalence: an
estimate with `definition_class: clinician_diagnosis_or_code` in a
`health_records_or_claims` or `registry` study whose estimand is point or period
prevalence is put in `cumulative_incidence` (`estimand_source:
coded_health_record`; it is the recording of a diagnosis code in a window, e.g.
TriNetX Kaplan-Meier incidence), otherwise `estimand_source: estimand`. For
contrasts, which carry no estimand, the family is taken from the estimates of
BOTH of its groups for that outcome and time, classified the same way
(`estimand_source: matched_estimate` on the same label, `matched_domain` on the
same domain); when those disagree or do not exist it is inferred
(`inferred_from_data_source`): health-record / registry data or code-based
estimates -> cumulative incidence, otherwise prevalence.

## `prevalence_bundle.json`

```
{
  "metadata": {...},
  "pools": {"excess": [...], "head_to_head": [...], "trajectories": [...], "sensitivity": {...}},
  "series": [...],
  "papers": [...],
  "cohorts": [...]
}
```
(`series` is null and `series_files` present in the split layout.)

### `metadata`

`schema` (`"prevalence-bundle/1"`), `extraction_schema`, `generated_at` (UTC
ISO), `inputs` (gold dir or JSONL, cohort and symptom maps, citation files, as
repo-relative paths), `n_papers`, `n_papers_usable`, `n_cohorts` (among usable
papers), `n_estimates`, `n_estimates_usable`, `n_contrasts`,
`n_contrasts_usable`, `n_derived_pairs`, `exclusions` (`{"estimate:<reason>" |
"contrast:<reason>": count}`, `kept` = usable), `methods` (`model`,
`tau2_method`, `ci_method`, `level`, `min_k`, `time_tolerance`,
`pool_all_domains`, `headline_families`), `time_bins` (`id`, `low_days`,
`high_days` (null = open), `label`, `nominal_months`), `days_per_month`,
`search` (for the methods section; null-valued fields when the files are
absent): `sources` (`{<source>: {n_queries, queries}}` from the config
`search:` block, e.g. `pubmed`, `europepmc`, `openalex_title`; queries
whitespace-normalised), `n_records` and `n_records_by_api` (rows of
`data/search_raw.csv`, by `source_api`, before de-duplication),
`n_unique_dois` (`data/search_dois.csv`, after de-duplication), `files`.
The gold-set bundle reports the project's search too, although its papers were
hand-picked.

### Pools (`pools.excess`, `pools.head_to_head`, `pools.trajectories`)

Every pool object has:

| field | meaning |
|---|---|
| `pool_id` | stable id, `"<kind>:<dim>=<value>|..."`; keys `pools.sensitivity` |
| `kind` | `excess`, `head_to_head` or `trajectory` |
| dimensions | `measure`, `outcome_family`, `exposure_class`, `severity_class`, `time_bin`, `estimand_family`, plus `comparator_class` (excess), `comparator_kind` (head_to_head) or `role` (trajectory: `exposed` or `comparator`; comparator trajectories with `exposure_class: "none"` are the uninfected background) |
| `time_bin_label` | e.g. "~6 months" |
| `unit` | `percentage_points`, `ratio` or `percent` (trajectories) |
| `headline` | outcome family is one of the six |
| `k` | number of cohorts pooled (one estimate per cohort) |
| `n_total` | sum of participants over the pooled studies (exposed + comparator for differences), null when unknown |
| `pooled` | null when `k < min_k` (2); otherwise `value`, `ci_low`, `ci_high`, `pi_low`, `pi_high` (95% prediction interval; null when k < 3), `p_value`, `tau2`, `tau`, `i2` (percent), `q`, `q_p`, `df`, `pool_scale` (`identity` / `log` / `logit`), `pooled_on_scale`, `se_on_scale`, `weights_percent` (aligned with `studies`), `method` (`model`, `tau2_method`, `ci_method`, `ci_dist`, `level`). `value`/CI/PI are in the pool's `unit`; `tau2` is on the pool scale |
| `single_study` | when `k == 1`: that study (same shape as a `studies` entry). Show it as a single study, never as a pooled result |
| `studies` | the pooled (or single) studies, see below |
| `paper_ids` | the contributing papers (DOIs), in the order of `studies` |
| `dropped` | candidates not used: `{row_id, paper_id, reason}`; reason is "same cohort (<cohort_id>) as <paper>" or "another estimate from the same paper chosen (<row_id>)" |
| `not_poolable` | one entry per cohort that has a value here but no standard error (no CI and no denominator), with `reason`; show, never pool |
| `note` | present when k >= 2 but pooling was not done |

A `studies` entry: `paper_id`, `key`, `cohort_id`, `row_id`, `source`,
`value` (pool unit: percentage points / ratio / percent), `ci_low`,
`ci_high` (reported CI for reported contrasts; for derived differences a Wald
95% CI from `se`; for trajectory points the paper's CI if given, else null -
use the series point's Wilson CI), `se` (pool scale), `n`, `n_exposed`,
`n_comparator`, `time_days`, `time_bin`, `outcome_label`, `canonical_symptom`,
`symptom_qualifier`, `rob_overall`, `baseline_handling`, `lab_confirmed`,
`records_based`, `verification_status`, `weight_percent` (when pooled); for
differences also `exposed_percent`, `comparator_percent`, `exposed_row`,
`comparator_row`; for ratios `reported_measure`, `model_label`,
`estimand_source`.

`source`: `reported_adjusted` / `reported_crude` (the paper's own contrast;
`row_id` is the contrast), `derived_pair` (computed here from the exposed and
comparator estimates, `exposed_row` / `comparator_row`), `estimate`
(trajectories).

#### `pools.excess` - excess over background (the headline)

Exposed group vs a comparison group of the same paper, by `outcome_family` x
`exposure_class` x `comparator_class` x `time_bin` x `severity_class` x
`estimand_family` x `measure`. `measure` is `risk_difference` (percentage
points) or one ratio: `risk_ratio` (includes prevalence ratios),
`odds_ratio`, `hazard_ratio`, `incidence_rate_ratio`. Differences and ratios,
and different ratios, are never pooled together. Only `comparator_class` in
`uninfected`, `other_infection`, `hospitalised_other_cause` forms excess pools.

Per paper, outcome family and pool, ONE candidate is used, in this order:
the paper's adjusted contrast > its crude contrast > a difference derived from
the two groups' estimates; then the whole cohort over a subset group; then the
plain form of the symptom (`canonical_symptom` equal to the family's plain
name - `fatigue`, `any symptom`, ... - unqualified before qualified); then the
largest n; then the latest time point within the bin. Then ONE per cohort: largest n, then the
latest report.

Derived differences pair an exposed estimate with the comparison group's
estimate of the SAME `outcome_label`, `estimand` and `definition_class`, both
whole-group, at a time within 15% (or 15 days), or the comparison group's
same named visit when it has no index date. Variance (proportion scale)
`p1(1-p1)/n1 + p2(1-p2)/n2` with a 0.5 continuity correction at 0% or 100%;
a reported 95% CI stands in for a missing denominator. Reported contrasts get
their SE from the CI (`(high - low) / (2 x 1.96)`, log scale for ratios); a
contrast without a CI is `not_poolable`.

#### `pools.head_to_head` - COVID vs another infection

The same candidates restricted to pairs where both groups had an acute
illness: exposed `exposure_class` is an infection and the comparator's
`comparator_kind` is a different one (influenza, other acute respiratory,
sepsis / critical illness, ...). Keyed by `comparator_kind` instead of
`comparator_class`. A contrast between two strata of ONE infection
(vaccinated vs unvaccinated COVID, hospitalised vs not) is in neither list.

#### `pools.trajectories` - raw prevalence over time

Whole-group, unconditional, uncensored estimates by `exposure_class` x
`severity_class` x `role` x `outcome_family` x `estimand_family` x `time_bin`,
pooled as logit proportions (random effects), back-transformed to percent,
with the 95% prediction interval. These are NOT excess: a raw prevalence
includes background symptoms. The `exposure_class: "none"`, `role:
"comparator"` pools give the background curve.

#### `pools.sensitivity`

`{pool_id: {...}}` for every headline-family pool with `k >= 2` (excess,
head-to-head, and trajectories other than the background). Each holds five
analyses, each `{k, n_total, value, ci_low, ci_high, pi_low, pi_high, i2,
tau2, single_study, paper_ids}` (`value` null and `single_study` set when k is
1):

| key | restriction (applied before the one-per-cohort choice) |
|---|---|
| `exclude_high_risk_of_bias` | drop papers whose `risk_of_bias.overall` is `high` |
| `new_onset_or_worsened_only` | `baseline_handling` in `new_onset_only`, `new_or_worsened` |
| `laboratory_confirmed_only` | exposed group confirmed by PCR, antigen, serology or unspecified laboratory test |
| `exclude_records_based_outcomes` | drop health-record / registry data sources and diagnosis-code outcomes |
| `leave_one_out` | list of `{omitted, omitted_row, k, value, ci_low, ci_high, i2}` (only when k >= 3) |

### `series` - cohort lines for the trajectory chart

One object per cohort x group kind (role, exposure, severity, era,
vaccination) x canonical symptom x estimand family x definition class x
baseline handling; draw a connected
line through `points` when `n_points >= 2` (Wuhan 6/12/24/36 months, Dubbo,
VA, RECOVER, ...).

`series_id`, `cohort_id`, `role`, `exposure`, `exposure_class`,
`severity_class`, `variant_era`, `vaccination_status`, `outcome_family`,
`canonical_symptom`, `symptom_qualifiers` (all qualifiers on the line),
`estimand_family`,
`definition_class`, `baseline_handling`, `headline`, `n_points`, `paper_ids`,
`group_labels`, `points` (sorted by time).

A point: `paper_id`, `estimate_id`, `row_id`, `group_label`, `outcome_label`,
`symptom_qualifier`,
`time_days`, `time_months`, `time_bin`, `time_label` (the paper's words),
`percent`, `ci_low`, `ci_high` (percent), `ci_source` (`reported` or `wilson`),
`numerator`, `denominator`. When one paper gives two entries for one line at
one time (a cohort and its matched subset; "fatigue" and "severe fatigue"),
one is the point: the plain symptom wording first, then the larger
denominator; the others stay in `estimates.csv`. Two papers of one cohort at
the same time are two points.

### `papers`

One per paper (usable or not): `paper_id` (DOI), `key` (short name),
`first_author`, `year`, `journal`, `title`, `doi`, `cohort_id`,
`cohort_label`, `cohort_name` (the paper's own), `cohort_reason` (why it was
linked), `design`, `data_source`, `sampling_frame`, `countries`,
`recruitment` (`[start, end]`, "YYYY-MM"), `n_participated`, `rob_overall`,
`risk_of_bias` (all domains with reasons), `usable`, `excluded_reason`,
`ineligible_reason`, `flags` (`figure_only_data`,
`supplement_referenced_for_estimates`, `tables_cited_but_absent`,
`source_conflicts`, `selected_for_symptoms`), `origin` (`gold` or
`pipeline`), `n_estimates`, `n_contrasts`, `n_excluded`.

### `cohorts`

`{cohort_id, cohort_label, paper_ids, keys}` for every cohort.

### Tracing a number to its quote

Every study, unpoolable entry and series point carries `row_id`
(`"<paper_id>#<estimate_id or contrast_id>"`; a derived difference has
`exposed_row` and `comparator_row`). That row in `estimates.csv` /
`contrasts.csv` holds the verbatim `quote` (may contain table markup),
`location`, `confidence`, `value_source` and `verification_status`.

## `estimates.csv` and `contrasts.csv`

One row per extracted entry, header as in `ESTIMATE_COLUMNS` /
`CONTRAST_COLUMNS` of `ber_core/prevalence_synthesis.py`. Empty cell = null.
`excluded_reason` is empty for rows synthesis may use; otherwise one of
`ineligible`, `status_<status>`, `selected_for_symptoms`,
`record_validation_error`, `removed_by_verification`,
`validation_error: <code>@<path>`, `unusable_group`, `conditional_on_outcome`,
`no_time_point`. Rows with an empty `excluded_reason` can still stay out of
pools: subgroup rows (`subgroup_stratifier` not `none`), censored values
(`value_operator` `<` / `>`), incidence rates, and domain `other`.

Estimates: `percent` is the paper's figure, `percent_value` the value used
(stated percent, else numerator/denominator x 100). `value_source` says where
the numbers came from: `verbatim` (all written in the paper), `calculated`
(the third of numerator / denominator / percent computed from the two the paper
gives, or a per-1,000 figure converted to percent), `inferred` (the denominator
is the group size from the table's column header because the cell gives only
n (%), or a similar step the paper implies but does not state; a quote may then
not contain the number itself). Inferred values are used like the others but
deserve a flag on the page. `estimand_source` is explained under
`estimand_family` above. Contrasts: `group_*` is
the exposed group, `comparator_*` the reference; `value` is in percentage
points for `risk_difference`, a ratio otherwise.

`verification_status`: `hand_checked` (gold set), `confirmed`, `corrected`,
`uncertain` (kept, flagged), `removed` (excluded), `unverified`.

## Age groups and pool candidates (the dashboard's age filter)

Every estimate and contrast row, series line and pool study carries `age_group`
(`children | adolescents | adults | older_adults | mixed | unclear`, from the
group's `age_group` in the extraction; contrasts use the exposed group's, with
`comparator_age_group` beside it). Series lines are split by age group, so a
cohort's child and adult groups are never drawn as one line. Papers carry
`age_groups` (the ages of their infected groups).

Each pool also lists `candidates`: every candidate study (with or without an SE)
as a study entry plus its pool-scale `y` / `se`, `age_group`, `year` and `pk`,
its rank under the per-paper choice order. Re-running a pool on a subset is:
filter the candidates; pool those with an SE after keeping the lowest `pk` per
paper and then, per cohort, the largest `n`, latest `year`, smallest paper id;
give each remaining cohort one not-poolable study. The publisher writes them to
the website as `pool_candidates.json` (keyed `<kind>:<index in page.json>`), and
`app/birds-eye-reviews/post-viral-symptoms/repool.ts` re-pools in the browser
when the reader unticks an age group: same selection, same REML / modified
Knapp–Hartung pooling, same sensitivity analyses
(`tests/test_prevalence_synthesis.py::test_pool_candidates_reproduce_the_choice_on_any_age_subset`;
website `tests/post-viral-repool.test.ts`).

## `time_curves` (excess over time, across studies)

`bundle.time_curves.curves`: one random-effects meta-regression per infection x
outcome family x comparison group (``ber_core/prevalence_timecurve.py``), through
the chosen studies of the point-prevalence risk-difference excess pools (all
severity classes together, so the curve and the forest plots use the same
evidence). Model: `y = b0 + b1 L [+ b2 L^2] + u_cohort + e`, `L = ln(months/6)`,
one random intercept per cohort (repeat reports are correlated), tau by REML,
Knapp-Hartung-type multiplier, t intervals with (cohorts - terms) df. The
quadratic term is kept only with >= 8 cohorts over >= 3 time bins and an interval
excluding zero. Each curve: `form`, `k` cohorts, `n` estimates, `tau`, `beta`,
`range_months`, `predictions` at 1/2/3/6/12/24 months inside the observed range
(each with `n_near`, cohorts within a factor of 1.5 of that time; < 3 is marked
thin on the page) and a 40-point `grid` for drawing. The page refits on filtered
studies with `timecurve.ts` (parity: website `tests/post-viral-repool.test.ts`).

## `prisma.json` (screening flow)

Written beside the bundle by `steps/synthesize_prevalence.py` (not for `--gold-dir`
runs) from `ber_core/prevalence_prisma.py`; schema `prevalence-prisma/1`. Every
count is recomputed from the artifact that decided it, so the flow can be rebuilt
mid-review and always matches the data:

| block | counts | source |
|---|---|---|
| `identification` | records per database, without a DOI, duplicates, unique, `n_other_methods` (papers assessed that never passed the screen, e.g. hand-picked landmark papers) | `search_raw.csv`, `search_dois.csv` |
| `screening` | keyword gate, AI title/abstract exclusions, passed (include / maybe), screened on the title alone | `prevalence_screening.csv` |
| `retrieval` | excluded for having no full report (conference abstract, news item: from `user_exclusions.json` reasons), not retrieved, conversion failed, awaiting conversion, readable | `user_exclusions.json`, the paper store |
| `eligibility` | assessed, awaiting assessment, excluded with `ineligible_reason` counts, eligible | `prevalence_extractions.jsonl`, overridden per paper by `prevalence_verified.jsonl` |
| `included` | reports read by synthesis, eligible but awaiting verification, cohorts, usable estimates and contrasts | the synthesis result |

Papers still in the pipeline are "awaiting" counts, never exclusions, and
`prevalence_prisma.check_flow` asserts that every stage closes (synthesis logs a
WARN if one does not). The same file carries `main_flow` / `exclusions` /
`sources` / `counts` for the website's shared `PrismaFlow` component;
branches with `pending: true` are in-progress papers, drawn dashed. The
publisher (`projects/post_viral_symptoms/_tools/publish_bundle.py`) copies it to the
website, where `/birds-eye-reviews/post-viral-symptoms/screening` renders it.

## What is excluded, and why (conservative rules)

- Papers judged ineligible, that recruited only symptomatic people, or with a
  record-level validator error.
- Estimates whose denominator is people who already have the outcome
  (`conditional_on_outcome`), entries with a validator error, and entries the
  verification step removed.
- Fewer than two cohorts: no pooled number, the single study is shown.
- Repeat reports of one cohort (`steps/link_prevalence_cohorts.py`):
  deterministic name / acronym + country + exposure + overlapping recruitment,
  plus one LLM pass over ambiguous pairs. The links and reasons are in
  `prevalence_cohorts.json` and `papers[].cohort_reason`.
- Confidence intervals use Knapp-Hartung (`modified_hksj`: never narrower
  than the Wald interval), so two-study pools have very wide intervals. That
  is intended.
