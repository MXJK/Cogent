# P4 local closeout — 2026-11-14

P4 local statistics, report/API/UI and offline pilot are implemented. This is a
working-tree delivery on top of existing uncommitted P0–P3 and unrelated frontend
changes, not a clean commit, deployment, production benchmark or paid-model run.
See [the contract](../../evals/P4.md) and [plan](../plans/agent-evaluation-optimization-2026-11-10.md).

P3 human TaskSpec reviews and Judge calibration remain pending. P4 does not fill
human labels or claim that gate complete. Real-provider budgeted experiments,
higher repeats selected from observed quality variance/cost, and the optional
external Harbor PoC remain separate, unexecuted work. No adapter, external write,
new database migration, merge, release or deployment was performed.

## Delivered behavior

- Versioned task-weighted and trial-weighted success, planned delivery/coverage,
  pass^k/pass@k and eligible-task counts. Missing/error/timeout trials never
  disappear from planned coverage or delivery. Partial reports say incomplete.
- Task-paired differences with per-category results and fixed-seed 2,000-sample
  task-cluster percentile 95% intervals. One task has no interval; small samples
  and degenerate intervals stay exploratory. Case/trial/artifact/configuration
  and grader identities remain attached to results.
- Exactly one declared model/system variable; all other recorded controls,
  dataset, grader-source hash, fixture and budgets must match. Actual normalized
  final prompts/tool schemas/thinking evidence is checked conservatively. A
  mutable remote model revision may still be unknown and is disclosed.
- First no-Provider-retry delivery versus successful delivery after retry;
  failure attempt history and known/unknown usage preserved. Efficiency is only
  computed on the same task/repetition where both sides succeeded. No overall
  quality/cost improvement score exists.
- Agent/Judge/environment USD separated. Fake calls have zero Provider charge,
  disabled Judge has zero charge; missing real price/billing/environment data
  stays null. No price table estimator or billing import is implemented.
- Workbench dev-suite/repetition controls, quality/safety/error/coverage first,
  explicit incomparability, original frozen historical comparison, expandable
  oracle and lazy-loaded question/answer/diff/evidence/attempt details.
- Manifest schema 2 / `paired_tasks_v1`; evaluator 3.1, app schema 3 and artifact
  schema 2 unchanged. README, plan, evals documents and handbook Parts 06/07/08,
  root and facts index synchronized.

## Counterexamples and integration evidence

`tests/test_eval_p4.py` verifies exact combination formulas, coverage for n<k,
A18 (2/10), timeout and unknown usage, retry versus first delivery, task-level
bootstrap/category units, deterministic intervals, artifact references, dataset/
grader/control mismatches, duplicate plans, missing task scores, prompt/tool/
thinking drift, and refusal to call low-token failure an improvement.
A controlled fake-provider integration performs real QueryService reads for two
3-repeat runs, verifies matched execution contracts and a comparable zero-delta
report, and keeps original comparison state unchanged.

[The synthetic paired report](evaluation-p4-2026-11-14/synthetic-paired.json)
uses two artificial binary-outcome tasks to demonstrate +50pp and [0,100]pp
interval with task-cluster resampling. It is a formula fixture, **not** an Agent
quality result. Existing P1–P3 tests retain safety proposal/execution, all-attempt
usage, cancellation, immutable evidence, oracle and baseline cases.

The actual stock-fake pilot executes two complete 20-dev × 3-repeat runs through
the existing EvalService and QueryService with fault injection. Both finish
60/60 trials; task-scoring coverage is **50%**, scored task success **0%**, and
comparison returns **incomparable / ungraded_trials**. This intentionally checks
that execution completion cannot impersonate complete quality scoring. The stock
fake model was not changed into a reference solver. No holdout tuning occurred.

## Verification

| Command | Final result |
| --- | --- |
| `.venv/bin/python -m pytest -q` | **998 passed, 12 skipped, 108 subtests passed**; existing Starlette warning |
| `.venv/bin/python -m compileall ai_agent_platform tests evals` | Passed |
| `.venv/bin/python -m pytest -q tests/test_eval_p4.py` | **13 passed** |
| `.venv/bin/python evals/run_evals.py` | **4/4** L0 |
| `.venv/bin/python evals/run_trajectory_evals.py` | **8/8** L1 |
| `npm --prefix frontend run build` | TypeScript + production build passed; existing >500kB chunk warning |
| `npm --prefix frontend test` | **20 passed**, 5 files |
| `node --test tests/test_eval_p0_ui.mjs tests/test_eval_p4_ui.mjs` | **2 passed** |
| `.venv/bin/python INTERVIEW_NOTES/validate.py` | **24 Markdown files / 52 capabilities**, structural validation passed; historical evidence drift notices retained |
| `git diff --check` | Passed |

Persisted [pytest](evaluation-p4-2026-11-14/pytest.txt),
[P4 tests](evaluation-p4-2026-11-14/p4-tests.txt),
[compileall](evaluation-p4-2026-11-14/compileall.txt),
[L0](evaluation-p4-2026-11-14/l0.txt), [L1](evaluation-p4-2026-11-14/l1.txt),
[frontend build](evaluation-p4-2026-11-14/frontend-build.txt),
[frontend tests](evaluation-p4-2026-11-14/frontend-tests.txt),
[UI tests](evaluation-p4-2026-11-14/ui-tests.txt), and
[handbook validation](evaluation-p4-2026-11-14/handbook-validation.txt) record actual commands.
No RAG code changed in P4; existing RAG pytest coverage ran in the full suite.

Final pilot [summary](evaluation-p4-2026-11-14/pilot-summary.json),
[comparison](evaluation-p4-2026-11-14/pilot-comparison.json), and
[complete frozen reports/artifacts/grades](evaluation-p4-2026-11-14/pilot-artifacts.tar.gz)
retain both run IDs and all 120 trial records. These are fake execution evidence,
not successful task-quality benchmarks.

The initial restricted full test run returned 996 passed, 12 skipped, 108 subtests
passed and one failure: the existing HTTP Hook test could not bind localhost.
It was rerun with local loopback permitted; no assertion was weakened and no test
was removed or skipped to hide that restriction.

Browser QA uses an isolated fake/in-memory app seeded with the **actual first
pilot's exported artifacts**, not a live production DB. Ego-browser verified
1440×900 desktop and 390×844 mobile (document scrollWidth equals viewport), dark
and light report presentation, explicit ungraded-trials comparison, and lazy
loading of a frozen trial's question/answer/evidence. Screenshots retain those
first-pilot IDs; the final pilot archive is a separate rerun after final manifest
identity fields were added. Automated UI tests cover HTML escaping, partial
coverage, missing costs and unscored status. This is not paid-model or production
browser validation.

The design detector found an existing 3px alert border (reduced to 1px) and an
existing progress-width transition (unchanged). Build size and existing Starlette
warning are reported with logs rather than treated as runtime failures.


Browser evidence: [desktop dark](evaluation-p4-2026-11-14/desktop-dark.png),
[desktop light](evaluation-p4-2026-11-14/desktop-light.png),
[mobile light](evaluation-p4-2026-11-14/mobile-light.png). The final desktop light
capture used the browser's actual window framing after theme change; explicit
1440px and 390px layout-width checks were performed. The isolated local server
and browser task were stopped after checks. Ego Lite reported an available
update; no upgrade was attempted.
