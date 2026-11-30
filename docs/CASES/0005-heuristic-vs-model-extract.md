# Case 0005 — Heuristic vs model extract on the shadow sample (n = 21)

- **Status:** Accepted; the fix shipped in `8b21f04`, `1bd80a3`, `78a69fa` (2026-11-08)
- **Date:** 2026-11-08
- **Code conforms to:** `job_hunter/pipeline.py` (`_do_extract`, `_defer_extract`,
  `_do_reject_or_surface`), `job_hunter/store.py` (`record_extract_failure`,
  `PROTECTED_EXTRACT_MODES`, `purge_expired_heuristic`),
  `scripts/oneoff/reextract_fallback.py`
- **Baseline:** [`evals/results/extract_shadow_check_2026-11-08.json`](../../evals/results/extract_shadow_check_2026-11-08.json)

> **As of 2026-11-08.** Thresholds quoted below (< 25 delete / 25–59 keep / ≥ 60 surface) and the corridor 50–70 are those of 2026-11-08; since 2026-11-09 the surface threshold is 50 and the corridor 40–60 (Case 0006).**

## Summary

From 2026-11-02 to 11-05 the account had no API credits. Scoring was already safe in
that situation (a failure defers the vacancy, since the October postmortem, Case 0003),
but **extraction was not**: on any error `_do_extract` silently fell back to the
heuristic extractor and the pipeline carried on, scoring and — below the cut —
*deleting* vacancies on fields the model had never seen. That is the same antipattern as
`score = 0` in October: an infrastructure failure silently lowers the quality of the
input a destructive decision relies on.

We measured what it cost, on the only deleted vacancies whose text still exists (the
shadow sample): **of 21 below-the-cut vacancies re-extracted by the model and re-scored
on the current system, 19 stayed under 25, 2 would have been kept (both 28), 0 would
have surfaced; the mean moved from 12.9 to 13.3.** In this small sample the heuristic
extraction did not visibly depress scores. The fix changes the behaviour regardless:
a failing extract now defers, and a vacancy extracted without the model is never deleted
by a low score.

## What happened (numbers)

- **125 vacancies** of that cohort survived with a failed-over extraction (8 / 55 / 34 / 28
  on 2–5 Nov): 75 still unscored, 38 `rejected`, 12 `surfaced`. 135 carry the marker
  overall (10 older ones).
- **≈ 210 were deleted** from the same cohort after scoring resumed on 6 Nov. This is an
  **estimate**: 21 of the 37 shadow rows lie in the cohort's id range and the shadow
  sample is a deterministic 10 % of model-scored deletions (± ~35 %). The deleted rows
  are gone with their audit trail; **how many of them had a fallback extraction is not
  known** (the cohort also contains ≈ 126 survivors extracted by the deliberate topic
  gate, so roughly half and half, but deletion rates are not equal).
- Cause chain: no credits → `llm_extract` raises → heuristic fallback → ingested items
  wait (scoring defers) → credits return on 6 Nov → backlog scored on poor fields → cut at
  25 → deleted.

## Methodology

- **What was measured:** whether re-extracting with the model changes the verdict
  (< 25 delete / 25–59 keep / ≥ 60 surface) for vacancies the heuristic path had
  scored under the cut.
- **Sample:** every `eval_shadow` row of kind `score` whose original id lies in the
  cohort's id range (11505–12191): **n = 21**, all with a stored text and an original
  score under 25. This is a read-only check: nothing was written to `work_items`.
- **How:** model extract (`llm_extract` + the deterministic `reconcile` pass, as in
  production), then the production scoring route (Haiku first pass, temperature 0,
  forced tool; the Sonnet judge only in the 50–70 corridor — it never triggered). 42
  Haiku calls, run through the spending guard (`--max-usd 0.26`, estimate printed first,
  `--confirm`).
- **Cost (measured from API usage):** 135,605 input / 0 cache-write / 0 cache-read /
  10,524 output tokens = **$0.188** (the estimate printed before the run was $0.25).

## Results

| After the model extract | Count | Share (95 % Wilson) |
|---|---|---|
| still < 25 — deletion confirmed | 19 | 90 % (71–97 %) |
| 25–59 — would have been kept as `rejected` | 2 (both 28) | 10 % (3–29 %) |
| ≥ 60 — would have surfaced | 0 | 0 % (upper bound 15 %) |
| mean score | 12.9 → 13.3 | |

New scores, sorted: 8 ×11, 12, 15, 18 ×6, 28 ×2.

## Limitations

- **n = 21 and one run.** "No visible effect" is not "no effect": two vacancies crossed
  the 25 line, and with zero of 21 reaching 60 the true share could still be up to ~15 %.
- **Selected on the outcome.** These are vacancies the heuristic path already scored
  *under 25*. The sample can only show scores rising or staying; it cannot show the
  opposite error (heuristic extraction *inflating* a score), and it says nothing about
  the 38 `rejected` (25–59) and 12 `surfaced` survivors, where the question is a different
  threshold. That is why a re-extract of the `rejected` ones was **not** run (estimated
  $0.43): the one measurement taken gave no reason to spend it.
- **Not the whole cohort.** Only the 10 % hash-sample of deletions exists as text; the
  other ≈ 190 deleted vacancies cannot be re-examined.
- **Same scorer, not a golden set.** Old and new scores come from the same model and
  prompt (no scoring prompt change between 6 and 8 Nov; not verified byte for byte).
  This compares two inputs to one scorer. It does not say which score is *right*:
  relevance against the operator's judgement was not measured.
- Shadow rows expire after 90 days, so the run is reproducible only while they exist.

## What changed

| Before | After |
|---|---|
| any extract error → silent heuristic fallback | credits/auth: vacancy stays `discovered`, no attempt burned, extract and scoring stop for the run; rate limit / 5xx / timeout / parse: up to 3 tries, then `extract_failed` (kept, never scored, never deleted) |
| no record of how a vacancy was extracted | `extract_mode`: `llm`, `heuristic:prefilter`, `:duplicate`, `:topic`, `:no-llm` |
| a low score deleted heuristically-extracted vacancies | topic-gated vacancies cut under 25 are kept as `rejected` for 30 days, then expired; each is copied (100 %, own row cap) to the shadow set to measure the gate's recall |
| invisible | ops lines `extract: deferred N (credits / transient / parse), failed(3x) W` (red on credits/auth or > 20 % failing) and `heuristic extract: kept N, expired M` |

The topic gate stays enforced. Whether it cuts real AI roles is now measurable from the
new shadow kind; that is the next data to read.

## Follow-up (2026-11-17): the gate's own gaps

The "next data to read" turned out to contain real misses. Read-only on production
(aggregates; the vacancy texts were not printed):

- **17 topic-gated vacancies later scored >= 40** (12 of them >= 50, so they were shown; one
  of those was sent as an application). The set is biased: rejected topic-gated rows are purged
  after 30 days while rows a human touched stay, so every vacancy older than 17 October that is still
  there is a hit. Unbiased, since 17 October: 8 of 557 scored (1.4 %) reached 40, 3 (0.5 %) reached 50, all
  three skipped by the operator. From 6 November: 0 of 393. The earlier reading "0 of 384 in
  8 days, upper bound 0.8 %" holds only for that window.
- **Not a fixed defect.** The word list had not changed since its first commit (`8245364`,
  2026-07-24), and the old filter would drop all 17 again today. Two causes: **vocabulary**, since
  `agent(s)` (11 of the 17, mostly "agents in production" in hn_hiring), `claude` (5), the Russian
  `ИИ` (2), `openai`, `llm(s)`, `transformers` were not in the list; and the **500-character
  window**, since hn_hiring posts open with a long company header and the first list word sits at
  556-1824 characters in 7 of the 17 (5 of them within 1500). By source: hn_hiring 8, channel_1 4, channel_2 2,
  jobicy, channel_3, channel_4 1 each (Telegram channel names are replaced: the repository is public).
- **Variants on the 432 topic-gated cards of the last 8 days** (the old filter drops every one of
  them, so "extra" = cards that would now go to the model). The added weekly cost is the LLM
  extract only (about $0.003 per card; Haiku scoring of topic-gated cards is already paid today):

| Variant | Closes of 17 | Extra cards / week | Extra $ / week (now) | Extra $ / week if scoring of gated cards were skipped (extract + score, about $0.009 each) |
|---|---|---|---|---|
| old list, 500 chars (before) | 0 | 0 | 0 | 0 |
| new words, 500 chars | 10 | 12 | 0.04 | 0.11 |
| old words, 1500 chars | 5 | 34 | 0.11 | 0.31 |
| **new words, 1500 chars (shipped)** | **15** | **54** | **0.17** | **0.49** |
| new words, whole text | 15 | 79 | 0.25 | 0.72 |
| `agent` narrowed (agentic / ai agent / llm agent / agent near an AI word), 1500 | 9 | 47 | 0.15 | 0.43 |

  None of the extra cards of the last 8 days had scored 40 or more (39 under 25, 13 in 25-39, 10
  unscored): the gain is recall on the rare real fit, paid for by about 54 more extracts a week.
  Narrowing `agent` loses six of the fifteen and saves $0.02 a week, so it was not taken. The whole
  text adds 28 cards per 8 days (about $0.08 a week) for no extra catch. The two still-missed
  vacancies are posts of 114 and 236 characters with no vocabulary at all.
- **Shipped:** the ten words above (whole-word, case-insensitive; `ии` never inside a word) and a
  1500-character window (`scoring._AI_TOPIC_KEYWORDS`, `_TOPIC_PROBE_CHARS`), pinned by
  `tests/test_topic_prefilter.py` (every new word, `ии` inside words, window edge at 1500, old words
  and off-topic posts unchanged, pipeline-level routing to the model extract). Skipping the Haiku
  scoring of topic-gated cards was deliberately left for the next step (below), after the filter fix.

## Follow-up (2026-11-17, step 2): scoring of topic-gated cards becomes a sample

With the filter fixed, the Haiku score of topic-gated cards is the largest recurring item left:
494 of 808 Haiku scoring calls in 8 days went to cards with no AI/ML/LLM word (384 scored, 110
parked as `insufficient`), about half of the weekly spend. Their scores almost never matter (0 of
384 reached 40 in 8 days; 8 of 557 = 1.4 % since 17 October, 3 reached 50, all skipped by the
operator), but they are also the only measurement of the gate's recall (the 100 % shadow copy
scores them). So they are not dropped, they are **sampled**:

- **Rule.** A card with `extract_mode = heuristic:topic` is scored only when a stable hash of its id
  falls in `scoring.TOPIC_SCORE_SAMPLE_SHARE = 0.28`; the rest skip the model, the page fetch and
  the park. Not 0 %: at 0 % the gate's recall would no longer be measurable, which is the reason
  the gate was cheap to trust in the first place. Not 10 %: at 10 % the sample is about 40 scored
  cards per 8 days, too few to see a rate near 1 %; at 28 % it is about 95 (the live 8 days:
  113 sampled cards, 95 of them scored). The share can be changed or rolled back without a
  code change: env `TOPIC_SCORE_SAMPLE_SHARE` plus a container restart (1 = score all as before, 0 = none).
- **Stable, not random.** The decision is a SHA-256 of the id, so the same card gets the same
  answer on every harvest and restart and a larger share only adds cards (tested, including across
  processes with different `PYTHONHASHSEED`).
- **What a skipped card is.** `extracted -> rejected` (new transition T29) with the journal reason
  `score skipped: topic gate, outside the sample`, no score (`relevance_score` stays NULL), no
  `scored` transition. It is not "score 0" and not "rejected by score", it is in no scored counter
  (own counter `topic_score_skipped`), it is invisible to the score filters, the analytics
  (`relevance_score >= 25`) and the golden-set frame (`select_frame` now excludes it), and the
  dashboard already renders a NULL score as "no score". Retention is unchanged: kept 30 days by
  `purge_expired_heuristic`, and the operator can still approve it (T26).
- **What is not skipped.** Cards added by URL (`source_channel = manual`), cards already parked
  (`defer_reason`), a run with no model client, and junk/duplicates (the free prefilter still comes
  first and records them as before). Cards the filter dropped despite looking like real vacancies
  behave exactly as before; only the Haiku score is skipped.
- **Savings on live data (8 days, no API).** After the filter fix 377 topic-gated cards with
  418 Haiku calls remain. At share 0.28: 113 cards sampled (30.0 %; 29.2 % on all 682 topic ids),
  293 Haiku calls and 1 judge call skipped, at the real call prices from `llm_usage`
  (Haiku $0.00593, Sonnet $0.01572) about **$1.53 a week**; 125 calls stay for measurement.
  For comparison: share 0.10 would save $1.94, 0.25 $1.61, 0.30 $1.49 a week.
- **What it costs in quality (estimate).** Cards outside the sample are not scored, so a real fit
  among them is neither shown nor noticed: since 17 October about 3 shown cards among 557 scored
  topic-gated ones (about 0.7 a week); the widened filter closes 15 of the 17 known miss patterns
  and the sample leaves 28 % of the rest, so roughly one shown card per four months is expected to
  be lost (all three recent ones were skipped by the operator anyway). The sample keeps measuring:
  if sampled cards start reaching 40 at a visible rate, raise the share or the filter vocabulary.

## Cost

Measured from API usage (`llm_usage`, step `eval:reextract_shadow_check`): the shadow check, 21 extractions + 21 scorings on Haiku, **$0.188** (the pre-run estimate was $0.25). The repair itself (`reextract-unscored`, 75 Haiku extractions, `eval:reextract_unscored`) cost **$0.217**. Nothing else was spent.

## Reproduce

```bash
# in the job-hunter container, while the 2026-11 shadow rows exist (90-day TTL)
PYTHONPATH=/app python scripts/oneoff/reextract_fallback.py shadow-check --max-usd 0.26
#   prints the estimate (≈ $0.25) and stops; add --confirm to spend, hard stop at the limit
```

Offline guards for the behaviour (database only, no API): `tests/test_extract_defer.py`,
`tests/test_heuristic_keep.py`, `tests/test_reextract_scripts.py`.
