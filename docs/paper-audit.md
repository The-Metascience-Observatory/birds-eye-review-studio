# Paper audit and treatment map

Two optional, review-agnostic tools that run over a finished dashboard bundle.
Neither is a pipeline step; both write one file into `projects/<slug>/data/`,
which `steps/export_dashboard.py` copies into the bundle.

| Tool | Reads | Writes |
|---|---|---|
| `scripts/paper_audit.py` | the bundle feed + each paper's full text | `data/paper_audit.json` |
| `scripts/build_trial_map.py` | the bundle feed (treatment arms) | `data/trial_map.json` |

## Paper audit

A funnel, each stage resumable and each a dry run without `--execute`:

```
screen   cheap model, two reads per paper      -> flags + reporting checklist
         (quotes searched in the paper; printed calculations recomputed in Python)
verify   stronger model, innocent explanation first -> upheld / in part / judgement call / rejected
check    requested recomputations via `metascience tool run` (optional)
recheck  a fresh call, told only where to look, on findings at severity >= 4
aggregate -> data/paper_audit.json
```

```bash
set -a; . ~/.config/ber/anthropic.env; set +a          # if using a prepaid API key
export BER_LLM_PROVIDER=anthropic_key BER_LLM_FALLBACK_PROVIDER=claude_cli
A="python3 scripts/paper_audit.py --config configs/x.yaml --feed <bundle>/trial_extractions.jsonl"
$A status
$A screen --execute && $A verify --execute && $A check --execute && $A recheck --execute
$A aggregate --execute
```

State lives in `projects/<slug>/paper_audit/papers/<doi-stem>.json`, one file per
paper, holding every stage's raw result, so nothing is re-bought on a re-run.

### Rules the code enforces

- **Flags are not findings.** Only issues the verifier upheld are exported, and
  each carries `checked_by` (verifier, script, second reader). Screen-only flags
  are counted, never listed.
- **Every quote must be in the paper.** `Source.verify` searches the exact text
  that was sent to the model; an issue with no findable quote is `withheld`.
- **Arithmetic is not trusted to a model.** The screen lists calculations the
  paper prints (count/denominator/percent, parts/total); `recompute` checks them.
  The verifier may request one toolkit check per numeric issue and says whether a
  `consistent` result would settle it (`if_consistent: drop`); only then does a
  consistent result drop the issue (`refuted_by_script`).
- **The second reader is independent.** It gets the passages and a neutral
  question, not the verifier's reasoning. `does_not_stand` makes the issue
  `disputed`.
- **The paper is data.** Each prompt fences the text behind a random nonce and
  ends with a data-not-instructions reminder; the model runs tool-less.
- **Controls.** Besides flagged papers, `verify` also takes the top
  `verify_top_rigor` papers (so "best" papers are verified) and a seeded random
  sample of `verify_control` unflagged papers, so the bundle can report how many
  issues the screen missed.

### Rigor score

`paper_audit.rigor_score` is a fixed 100-point sum over the reporting checklist
(randomization 30, blinding 15, registration 15, sample size 12, control 10,
attrition and analysis set 10, validated outcome 5, multiplicity 3). An answer
earns credit only if its supporting quote is found in the paper; registry dates
override the paper's own account of when it registered. It scores what is
reported, not whether the treatment works. "Best" papers are verified papers with
no confirmed issue above `best_max_severity` and no retraction, ranked by score.

### Severity

The forensic toolkit's 1-7 ladder (`trivial` ... `fatal_error`). For design and
interpretation problems the same numbers grade how much of the headline
conclusion survives; the prompts define both readings.

### Optional pieces

- `metascience` on PATH (the Forensic Metascience AI Toolkit): enables `check`.
  Only `TOOL_WHITELIST` tools are ever run.
- `projects/_resources/retraction_watch.csv`: retraction matches per DOI.
- ClinicalTrials.gov: the first NCT id in a paper is looked up and cached under
  `paper_audit/registry_cache/` (`--offline` to use the cache only).

## Treatment map

`build_trial_map.py` asks a model once for a two-level taxonomy of the treatment
names in the feed (`trial_map/taxonomy.json`, hand-editable), files each name
into a cluster (`trial_map/assignments.json`, only new names are sent on later
runs), and lays the studies out deterministically: one disc per treatment, oldest
study at the centre, discs packed inside their domain. Re-running after a refresh
keeps cluster ids, so the map changes only where studies were added.

## Reusing for another review

Nothing in the audit or the map is specific to one disease. Both need a Bird's Eye Review
treatment feed (pass-2 records of interventional trials) and the review's paper store. The
rigor checklist assumes clinical trials, so prevalence or diagnostic reviews do not fit.

1. **Audit:** `python3 scripts/paper_audit.py --config <config> --feed <bundle>/trial_extractions.jsonl
   --designs RCT,crossover,quasi-experimental,before_after,pre_post <stage> --execute`, for each stage
   `screen`, `verify`, `check`, `recheck`, `aggregate`. Run `status` first to see the plan. It writes
   `projects/<slug>/data/paper_audit.json`.
2. **Map:** `python3 scripts/build_trial_map.py --config <config> --feed <same feed> --execute`.
   The first run writes `projects/<slug>/trial_map/taxonomy.json`. Read it and adjust it by hand,
   because later runs keep it and only file new treatment names. Output is
   `projects/<slug>/data/trial_map.json`.
3. **Verdicts (optional):** `scripts/classify_trial_verdicts.py` fills `trial_verdicts.csv`, which
   colours the map by result.
4. **Website:** the export copies `paper_audit.json` and `trial_map.json` into the bundle. In the
   website repo, a review gets the page with a 10-line route,
   `app/birds-eye-reviews/<review>/trial-audit/page.tsx`, rendering
   `<PaperAudit data={loadAuditPage("<review>", "<Label>")} reviewSlug="<review>" … />`. Everything
   else (`lib/paper-audit/load.ts`, `components/paper-audit/`) is shared. A new review slug must
   also be added to `ReviewSlug` in `lib/birds-eye-reviews/data.ts`.

## API key with CLI fallback

`BER_LLM_PROVIDER=anthropic_key` runs the `claude` CLI on `ANTHROPIC_API_KEY`.
With `BER_LLM_FALLBACK_PROVIDER=claude_cli`, a "credit balance is too low" error
switches the rest of the run to the host login (the key is removed from the child
environment, and the usage guard engages). Without a fallback it stops the run
with exit 2 instead of failing every remaining paper. The fallback is never taken
for a scoped caller (`llm_context`) or a managed run.
