# Case 0008 — Padding the Haiku score prompt to reach the cache floor (62 vacancies)

- **Status:** Accepted. Decision: not adopted; nothing changed in production.
- **Date:** 2026-12-02
- **Code conforms to:** `job_hunter/llm.py` (`build_score_system`, `should_cache_system`, `estimate_tokens`),
  `evals/common.py` (`gate`, `make_client`, `UsageMeter`)
- **Baseline:** none committed. The aggregates are in this write-up; the per-vacancy results contain model replies and stay
  local (the repository is public).

> **As of 2026-12-02.** Minimum score kept 25, corridor 40–60, surface threshold 50, score prompt v2, Haiku 4.5.

## Summary

**Question.** The Haiku score prompt (tools + system) is below the 4096-token floor at which prompt caching starts, so
every call pays full input price. Could a text that only restates rules the prompt already contains be added to reach
the floor, saving about 49 % of the Haiku score cost, **without changing the scoring**?

**Answer.** The cache works, the scoring does not stay the same. With the added text (about 2.8 thousand characters,
+858 tokens by the code's estimate) the prefix is 4172 tokens against the 4096 floor, 60 of 62 calls read it from the
cache, and the same 62 vacancies cost 45 % less. But **11 of 62 vacancies changed route and 7–8 changed verdict class**, and
a repeat of both arms on the 17 most contested vacancies gave **identical scores 17 of 17 times in each arm**, so the
difference is the added text and not run-to-run noise. Under the decision rule fixed before the second stage: not going
to production.

**What the case shows, and what it does not.** A text that looks neutral (a restatement of existing rules and worked
output formats with a placeholder instead of a number) moves scores, and that cannot be known without measuring. It does
not show that a cache on Haiku cannot be reached some other way.

## Methodology

- **What was measured.** Per vacancy, the Haiku first-pass score under two system prompts, the cache fields of the API
  usage, and the dollars. The Sonnet judge was not called.
- **Sample.** Vacancies of the labelled golden set ([Case 0006](0006-golden-set-and-geo-guard.md)), **not** from the held-out
  split, scored in the earlier frame run and with a stored text, whose earlier score lies in **17–68** (±8 around the
  thresholds 25, 40, 50, 60). That is 75 labelled rows; 13 of them repeat the same vacancy (control pairs), so the run
  scored each vacancy once: **n = 62**. One labeller.
- **Arms.** Haiku 4.5, `temperature` 0, the production forced tool (`submit_score`), the loaded private profile, prompt v2,
  one vacancy per call, one thread.
  - **A:** the prompt as it is. Its prefix is below the floor, so no cache is requested.
  - **B:** the same prompt with an added block before the output-format section: six reading notes that repeat existing
    rules (the posting is the source of truth; judge by responsibilities, not the title; skills in development are not
    experience; salary, location and permits are not scored; classify requirements hard / soft; reply language) and five
    worked examples of the output format with `NN` standing for the score. No numeric anchors were added: an anchor sets
    the scale and cannot be written without moving it. The cache is requested by the existing rule, since the prefix
    estimate now clears the floor.
- **Route and verdict class.** From the Haiku score: below 25 deleted; 25–39 kept as rejected; 40–60 corridor (the Sonnet
  judge decides); above 60 shown without the judge. Verdict class: *no* (below 40), *judge* (40–60), *yes* (above 60). The
  flags are the same in both arms, so only the score moves the verdict.
- **Spending guard.** Stage 1 limit $1.20 (pre-run estimate $0.957, upper-bound style: output 420 tokens, calibration 1.085);
  before every call the script checks that spent plus the call's upper bound stays under the limit (the stock meter stops
  only after the limit is crossed); one thread, because parallel first calls would all write the cache; results saved after
  each call. **Canary:** the first two B calls run first; run A starts only if the second shows a cache read.
- **Stage 2b.** A and B repeated on the 17 most contested vacancies (the 11 with a route change and the other 6 with a
  score difference of 5 or more), limit $0.20 (estimate $0.169).
- **Decision rule, recorded by the operator before stage 2b, not changed afterwards:**
  1. A repeat of A gives at most 1 route change out of 17 → there is no noise, the added text is the cause, not going to
     production.
  2. A drifts comparably to the A / B difference → cannot be separated, not going to production.
  3. B is more stable than A → to be discussed separately.
- **Why the saving was expected.** From `llm_usage` over 7 days, 413 of 420 Haiku score calls came within 5 minutes of the
  previous one (7 cold starts), which projects about 49 % of the Haiku score cost (about $1.3 a week of $2.64). A projection,
  not a measurement.

## Results

**Cache (stage 1).**

| | A | B |
|---|---|---|
| calls | 62 | 62 |
| cache write / read tokens | 0 / 0 | 8344 / 250 320 (2 writes of 4172, 60 reads of 4172) |
| cost, measured | $0.4005 | $0.2188 (−45 %) |

The canary passed (write 4172, then read 4172). The two writes are the canary and the first call after run A, when the
cache had expired. The real prefix is **4172 tokens against the floor of 4096: a margin of 76 tokens (1.9 %)**. The code's
offline estimate was 4248, 1.8 % above the real value.

**Scoring, A against B (n = 62).**

| | |
|---|---|
| identical score | 40 of 60 scored in both arms (2 vacancies were "nothing to judge" in A, 1 of them also in B) |
| score changed | 20: **14 up, 6 down**; mean absolute change 3.08, maximum 20; 15 changes of 5 or more |
| **route changed** | **11 of 62** |
| – corridor → shown without the judge | 5 (labels: 3 *no*, 2 *yes*) |
| – corridor → kept as rejected | 2 (1 *no*, 1 *yes*) |
| – deleted ↔ kept | 3 (all *no*) |
| – "nothing to judge" → scored | 1 |
| verdict class changed | 7 (8 with the "nothing to judge" one); the *yes* label lost in 1 |

**Noise (stage 2b, 17 vacancies).**

| Pair | Route changes | Score differs | Change of 5 or more |
|---|---|---|---|
| A against A′ | **0 of 17** | 0 of 17 | 0 |
| B against B′ | **0 of 17** | 0 of 17 | 0 |
| A against B | 11 of 17 | 17 of 17 (11 up, 5 down; 1 with a missing A score) | 15 |

**Format.** The `NN` placeholder was never copied into an answer (0 of 61 in B). Answers with 2–4 bullets: 57 of 61 in B,
48 of 60 in A; the difference is answers without any explanation text (9 in A, 3 in B).

**Decision.** Rule 1 applied: not going to production. No code was changed, no pull request for the text was opened. The
issue was closed with these numbers ([#41](https://github.com/dontkaiad/job-hunter-agent/issues/41)).

## Limitations

- **Only the 17 most contested vacancies were repeated.** The other 45 were not; they either matched between A and B or
  differed little. "No noise" is shown where it matters for the rule, not for the whole set.
- **The Sonnet judge was not run.** What it would have decided for the 7 vacancies that left the corridor in B is unknown;
  the case compares first-pass routes, not final verdicts.
- **One model and one prompt.** Haiku 4.5, prompt v2, `grade_by_requirements` off. The longer prompt variant
  (`grade_by_requirements`) was not tested; its prefix is a little longer, but with a 76-token margin a shortening of the
  profile by that much switches the cache off.
- **One labeller; the sample is a band, not a random draw.** It covers scores 17–68; the 19 labelled rows far from the
  thresholds were not run. The earlier scores used to pick the band come from older versions of the scorer.
- **Temperature 0 repeated twice is not a guarantee.** 17 of 17 identical repeats within one hour do not cover a model
  update or a different day.
- **The saving is a projection plus one measurement.** The 49 % came from call spacing in `llm_usage`; the measured −45 % is
  on the golden-set vacancies in one sitting, not on a production week.
- **The offline estimate.** An earlier calibration said the estimator undershoots by about 6 %; for this prompt it
  overshot by 1.8 %. One prompt, so no new rule of thumb.
- **No committed baseline or script.** The model replies are in the per-vacancy results, which stay local; the run script
  was a one-off wrapper over `evals/common.py` and is not in the repository.

## Cost

Measured from API usage (`llm_usage`, Haiku only, no Sonnet calls): stage 1 **$0.6193** (124 calls, step `eval:cache_pad`;
A $0.4005, B $0.2188; pre-run estimate $0.957, limit $1.20), stage 2b **$0.1646** (34 calls, step `eval:cache_pad2`;
estimate $0.169, limit $0.20). Total **$0.78**.

## Reproduce

Not reproducible from the repository: the added text and the one-off run script are not committed, and the per-vacancy
results stay local. What can be checked here:

```sql
-- the spend of the two stages (production database, read-only)
SELECT step, count(*), sum(input_tokens), sum(cache_write_tokens), sum(cache_read_tokens), sum(output_tokens)
FROM llm_usage WHERE step LIKE 'eval:cache_pad%' GROUP BY step;
```

To repeat the idea: build the score system prompt for Haiku with `build_score_system`, insert the new block before the
output-format section, run the production call over the golden-set vacancies with the guard from `evals/common.py`
(`gate`, `make_client`) and `--max-usd`, and compare A against B and a repeat of A against A. Offline checks are unaffected:
`python -m evals offline`.
