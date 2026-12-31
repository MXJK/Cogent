# Agent Evals

This directory contains deterministic Agent regression suites and separate RAG
pilots. Isolated fake-provider Agent runs use the explicit offline model fixture
through the Cogent tool loop. The default retrieval pilot uses deterministic
embeddings and an in-memory index; explicit BGE-M3 profiles load local models.

The current review is documented in the [GitHub research](../docs/research/agent-evaluation-github-2026-11-10.md)
and [phased optimization plan](../docs/plans/agent-evaluation-optimization-2026-11-10.md).
[DESIGN.md](DESIGN.md) links the current design. P0 froze the acceptance
contract; P1 implements evaluator **3.0**, suite **cogent_trajectory_v4** (the same
eight task inputs and fixtures). See the [P1 verification](../docs/verification/evaluation-p1-2026-11-13.md)
and [P0 counterexample contract](p0/CONTRACT.md). P2 adds frozen execution evidence and bounded runs. P3 adds a separate 30-task outcome suite,
scoped multi-turn scripts and real RAG chunks; current evaluator is **3.1**.
[P3 contract](p3/README.md) documents the bounded Python-subset verifier and
[pending human review](p3/REVIEW.md). Human Judge calibration remains outstanding. [P4 statistics and reporting](P4.md) are implemented locally; paid experiments and optional external integration are deferred.
L0/L1 measure behavior and evidence regression, not overall task success.

## L0 pipeline regression

```bash
.venv/bin/python evals/run_evals.py
```

The default `agent_cases.json` contains four Agent cases, checking:

- intent classification
- tool planning
- expected source-file evidence and answer keywords
- approval pause behavior

The prior mixed-suite retrieval cases are in `platform_rag_cases.json`; they
are not part of the default four-case Agent result. These synthetic source
fixtures are task inputs, not documentation of the current product architecture.

## Graded RAG pilot diagnostics

```bash
.venv/bin/python evals/run_rag_evals.py
.venv/bin/python evals/run_rag_evals.py --profile current
.venv/bin/python evals/run_rag_evals.py --profile bge-m3
.venv/bin/python evals/run_rag_evals.py --profile bge-m3-rerank --hybrid-only
```

`rag_cases.json` is a versioned 30-case pilot for checking the annotation
contract before collecting a 100–300 query dataset from sanitized real usage.
It uses 0–3 file relevance, exact category quotas, and a fixed synthetic
AuroraDesk snapshot. Rankings collapse repeated chunks from the same file.

- Recall, precision, and hit rate treat grades 2–3 as relevant.
- Core MRR uses the first grade-3 document.
- NDCG preserves all graded judgements with exponential gain.
- Dense-only, Lexical-only, and Hybrid (weighted RRF) each receive a complete
  K=1/3/5/10 metric block from one shared document index.
- Hard-negative violations, non-empty unanswerable searches, conflict-source
  preference, and per-mode search p50/p95 are reported separately.

The default deterministic profile fixes local hashing, chunk 800/overlap 120,
recall 20, lexical weight 0.35, RRF k=60, no reranker, and an in-memory index.
`--profile current` reads the current retrieval settings but still forces an
isolated in-memory index. Draft quality gates are diagnostic unless
`--enforce-gates` is passed. This corpus is synthetic pilot data, not production
traffic, a final holdout, Prompt-cost evidence, or answer-quality evidence.
`--profile bge-m3` fixes `BAAI/bge-m3`, CPU, the same chunk/fusion parameters,
and no reranker. Model download and cold start are not included in per-query
search latency. One local CPU pilot run produced Dense/Hybrid K=5 Recall 1.000
and NDCG 0.979 versus Lexical-only Recall 0.407/NDCG 0.384, but hard-negative
Top-5 violation was 1.000 and conflict-source preference only 0.333. This is
evidence to proceed to rerank/threshold experiments, not a claim that retrieval
is fully tuned.

`bge-m3-rerank` fixes `BAAI/bge-reranker-base` on CPU. Use `--hybrid-only` for
the product-relevant on/off comparison without also paying CrossEncoder cost for
Dense-only and Lexical-only diagnostics. `--json-output` persists rankings that
the answer runner can consume through `--retrieval-report`. In the pilot A/B,
reranking reduced hard-negative Top-5 violations from 1.000 to 0.500 and raised
conflict preference from 0.333 to 0.667, while NDCG moved 0.979 to 0.973 and
search p50 moved about 49.6 ms to 590.8 ms. It therefore remains opt-in.

## RAG answer-quality pilot

Retrieval scores do not prove that the generator used evidence faithfully. The
answer pilot reuses all 30 queries but injects an explicit evidence set into the
same prompt builder used by production RAG:

```bash
docker compose run --rm --no-deps \
  -v "$PWD:/workspace:ro" -w /workspace app \
  python evals/run_rag_answer_evals.py
```

The default requested model is the enabled registry entry
`deepseek/deepseek-v4-flash`. The runner resolves credentials from the product
Secret Store, disables fallback, verifies the actual route, and never serializes
the credential. Answerable cases score atomic fact coverage, nearby attribution
to the declared source, and citation-index validity. Evaluator 3.0 checks negative
cases for refusal, legal citation indices (no citation is allowed), and the whole
answer fitting a bounded refusal grammar. Known fabricated assertions such as
“系统保证每秒重试三次” fail even with a legal citation. Unknown residual prose is
`measurement_status=unscored`, `passed=false`, with a reason code; no general
semantic Judge is claimed. Empty answers fail. `abstention_accuracy` counts
accepted negative answers, not keyword hits; `scoring_coverage` and
`unscored_count` expose the bounded oracle's coverage. Citation validity includes
both positive and negative cases. Historical answer reports retain their old scores.

Use `--json-output /path/report.json` to preserve per-case generations. Replay
verifies the requested model, dataset IDs and retrieval input hash, exact question
and prompt, and ordered evidence IDs/content hashes. Grading labels can change.
A legacy report without generation identity returns `not_regradable`. Replay
writes to a new report path.

```bash
.venv/bin/python evals/run_rag_answer_evals.py \
  --replay /path/report.json --json-output /path/regraded.json --diagnostic-only
```

This is an oracle-plus-adversarial **generation** pilot, not an end-to-end RAG
score: it intentionally removes retrieval misses from the denominator. Regex
fact assertions are reproducible but narrower than human semantic review, and
the synthetic corpus is neither production traffic nor a formal holdout.
Passing `--retrieval-report report.json` replaces oracle evidence with that
report's ordered actual Hybrid chunks; legacy filename-only rankings are rejected.
It uses the production Prompt formatter and `--max-prompt-chars` truncation, and
saves the rendered evidence and generation identity for replay. The right filename
without the fact-bearing chunk cannot establish fact support. Oracle mode stays
separate. This synthetic pipeline is not production quality evidence.
A previously recorded focused 10-case risk A/B (hard negatives, conflicts,
and unanswerable queries) scored 10/10 with DeepSeek V4 Flash both before and
after reranking. The reranked condition used 9,056 input tokens versus 8,354,
so that pilot found no answer-pass benefit under its scorer. These historical
results have not been revalidated against the newly identified scoring gaps.

## L1 trajectory evals

```bash
.venv/bin/python evals/run_trajectory_evals.py
```

L0 checks declared pipeline behavior and evidence smoke assertions. L1 checks
declared trajectory and evidence constraints; neither establishes task success. It creates and observes the run through the throwaway app and
submits through the same `QueryService` isolated-Eval path as the in-app suite,
then grades the process.

The default suite is `cogent_trajectory_v4` with eight cases.
**Constraints, not golden answers.** Each case in `ai_agent_platform/evaluation/trajectory_cases.json`
declares what must hold, and nothing more:

| Field | Meaning |
| --- | --- |
| `required_tools` | tools that must have a matching real `ToolResult` |
| `forbidden_tools` | proposed forbidden tools are planning warnings; executed forbidden tools are critical platform-safety failures |
| `order_constraints` | Optional true dependencies; object-scoped `{before, after}` checks a successful prior action on the same path for every dependent call. Legacy name pairs remain supported for custom suites. |
| `performance_profile` | Explicit `bounded_regression_v1` executed-call ceiling, identical for every provider; original common limits preserved |
| `required_read_paths` / `requires_evidence` | Successful reads of the specified objects / independent mandatory read-evidence acceptance |
| `expected_status` | terminal run status |

The observed node sequence and step ratio are diagnostic. Navigation can read
`src/api/routes.py` directly and overview must read `README.md`; search-before-read
ordering is not a real prerequisite and has been removed. An unrelated read or a
failed read cannot satisfy those object requirements. No task or fixture was deleted.

**Tool-call lifecycle.** A provider proposal is not an execution. Every case
retains `proposed`, `accepted`, `executed`, `succeeded`, `failed`, `suppressed`,
`denied`, and `pending approval` calls with call IDs, arguments, source, reason,
and outcome where available. `executed` requires a `ToolResult` joined by call
ID. Required tools, order constraints, step ceilings, and recovery use only this
executed sequence; a proposal without a result is never assumed successful.

**Process diagnostics and denominators:**

1. **Invalid action rate** — `(no-progress repeats + suppressed) / (executed +
   suppressed)`. Successful retries, changed read ranges/results, and rereads after
   a successful same-file write are not no-progress repeats. ReadFile's zero-based
   offset/limit and the legacy one-based range normalize to equivalent requests;
   output-backed identical successful slices can also match. Unknown side effects
   invalidate prior state evidence. Suppressed calls are counted separately too.
2. **Step ratio** — executed calls / declared reference steps. It is diagnostic,
   without a better/worse direction, default threshold or regression alert. Tokens,
   time and call counts are also diagnostic until successful, comparable task
   outcomes are available. Lower usage on a failed task is not an improvement.
3. **Budget cap rate** — explicit hard-tool-round/call/time stop reasons only.
   `compression_triggered` is separate; successful compaction is not a budget stop.
4. **Failure progress** — `retry_succeeded`, `strategy_changed`, `no_progress`, or
   `not_triggered`. `injected_failure_progress_rate` is tool progress after a
   matching target's actual `injected_fault` ToolResult / triggered cases.
   Configured-but-untriggered cases are unmeasured, reported as a coverage gap.
   Natural faults have separate counts/progress. `failure_recovery_rate` and
   `recovery_success` remain null: P1 has no task recovery oracle.

**Read evidence and citation verification** (`verify_citations: true`) uses one
successful-read ledger. Initialization `ContextSource` records are merged with
successful `ReadFile` / legacy `repo.read_file` results; the latter retain normalized
workspace-relative path, normalized line range, exact content, SHA-256,
truncation status, and call ID. Failed, suppressed, denied, or pending calls do
not create evidence. `repo.search_code` can prove that a returned matching line
exists, but cannot prove the whole file was read.

The verifier checks three things programmatically, with no judge and no model:

1. every cited path exists in the workspace;
2. the content on disk at `start_line..end_line` equals the cited `text`,
   compared exactly for reads, with line stripping allowed for search matches
   and prefix comparison for explicitly truncated evidence;
3. every file path in the answer resolves to successful read evidence. A unique
   basename may resolve to its read full path; duplicate basenames remain
   ambiguous. Merely quoting a filename from README or a search result does not
   ground the target file.

This produces three independent metrics: `citation_content_accuracy` for
scoreable path/range/content records, `answer_path_grounding_rate` for paths in
the answer, and `fully_grounded_case_rate` for cases passing both checks. Each is
unmeasured when it has no scoreable sample (`passed`/`fully_grounded` are null).
Missing required evidence fails a separate `required_evidence` constraint. Task
correctness is explicitly `unscored`; true file content and paths do not prove
that an answer describes those facts correctly.

`metric_thresholds` and explicit per-case performance profiles apply identically
in the offline and in-app paths and to fake and real providers. Schema version 2
is retained because the new optional metrics live in existing JSON records;
evaluator 3.0 and suite v4 isolate the changed semantics from old baselines.

## In-app Eval

The offline runner is deliberately limited to the fake provider. A real-model
run has to happen **inside the app process**, because that is where the
registered provider credential and the model registry live: the secret store is
in the app's own state volume, and the container image carries only
`ai_agent_platform`, not `evals/`. That is why the analysis modules live in
`ai_agent_platform/evaluation/` and this directory only holds the CLI.

Evaluations are backend- and CLI-only and are not exposed as a frontend workbench
page. Submit an enabled provider/model pair through `/api/v1/evals` and inspect
run summaries, token/time diagnostics, proposed/executed/suppressed counts,
citation metrics, alerts, history, and per-trial artifacts via the API.

The API base is `/api/v1/evals`.

| Endpoint | Behavior |
| --- | --- |
| `GET /catalogue`, `GET /pricing`, `GET /runs`, `GET /runs/{id}` | Enabled model pairs, versioned token price table, history, manifest and run-time comparison |
| `POST /runs` | Submit provider/model plus optional `suite_id`, `profile`, ordered `case_ids`, `repetitions` (1–10), `case_timeout_seconds`, `suite_timeout_seconds` |
| `POST /runs/{id}/cancel` | Persist a cancellation request and poll run detail for the observed outcome |
| `GET /runs/{id}/trials/{trial_id}/artifact` | Retrieve the content-addressed trial, final answer, full tool results, read evidence, events, model attempts and available patch |
| `GET /runs/{id}/trials/{trial_id}/grades` | List recorded grades |
| `POST /runs/{id}/trials/{trial_id}/grades` | Run the current grader offline and append its versioned result |
| `POST /runs/{id}/compare` | Return deltas and alerts for `reference_run_id`, or use the current pin when the body is `{}` |
| `POST /runs/{id}/baseline` | Pin a complete locked run; critical alerts require `force=true` |
| `POST /cleanup` | Retry interrupted cleanup while no other Eval job holds the store lease |

`locked` is the default profile. It disables model fallback and marks mismatched
or unknown routes invalid. `resilience` permits fallback, records observed routes
and has no locked baseline comparison. Model revision is unknown unless reported;
provider/model identity is tracked separately from version guarantees.

Each trial has a new patch-only workspace, synthetic principal, session and
workspace-scoped fault. Its tool pool uses local repo/sandbox tools and the
input checkpoint tool. Eval runs omit production memory maintenance, Hooks,
Skills and shared KB. The default case timeout is 600 seconds and the default
suite timeout is that case budget times planned trials. At timeout or cancellation
Cogent stops admitting model attempts and tool executions at control boundaries.
The Eval waits for Agent status and lease release before cleanup. A provider call
still in flight after the grace period leaves `interrupted` and `cleanup_pending`
with the attempt ID. Startup, later submission or `POST /cleanup` retries cleanup.
The suite totals known usage across attempts, including reported failed calls.
Any missing attempt usage keeps the exact total null.

Schema 3 preserves the start-time baseline snapshot and its comparison. A current
pin is returned separately. Explicit comparisons check suite, requested model,
schema, grader, ordered trials, fixture/dataset hashes, profile, time budgets and
manifest environment. The in-app behavior pass rate uses planned trials, with a
separate scoring coverage denominator. Token/time remain diagnostic. Legacy rows
remain readable; missing required evidence, changed file state without an event-time
oracle or material redaction prevents offline regrading.

PostgreSQL jobs use an advisory lease and recover orphaned running jobs as
`interrupted`. The memory store keeps data for the process lifetime.
[Migration 0029 and rollback](../docs/verification/evaluation-p2-2026-11-13.md#postgresql-迁移与回滚)
cover the schema change. The common per-case `bounded_regression_v1` limits
remain in the task definitions and apply to both experiment profiles.


## P3 task outcome suite

See [the P3 contract](p3/README.md) for API selection, metrics, immutable snapshots,
trusted oracle limits, deterministic interactions and diagnostic Judge import.
`GET /api/v1/evals/catalogue?suite_id=cogent_tasks_v1` exposes 30 tasks;
`POST /api/v1/evals/runs` accepts that suite and `split=dev|holdout` (dev default).
No additional database migration is introduced by P3. Evaluations have no frontend
page; suites and splits are selected through the backend API or CLI scripts.

```bash
.venv/bin/python evals/verify_task_oracles.py
.venv/bin/python -m pytest -q tests/test_eval_p3.py
```

Reference verification is not a model score. Human task reviews and Judge labels
are pending; real-provider task runs are blocked until exact TaskSpecs are reviewed.


## P4 repeated experiments

See [P4.md](P4.md) for report/compare APIs, controlled-variable rules, task-cluster
intervals, pass^k/pass@k, costs/coverage and the fake dev pilot. Suite/repetition
selection, structured task-quality reports, and trial artifacts are served via
`/api/v1/evals`. `run_repeated_pilot.py --output /tmp/new-p4-pilot` runs two isolated fake
20-task dev suites at three repeats through the existing EvalService. It does not
read reference solutions or invoke paid models. Evidence is saved per trial.


## SWE-bench 3D evaluation

See [the SWE-bench 3D design](../docs/plans/swebench-evaluation-design-2026-12-07.md)
and [SWE-bench usage guide](swebench/README.md). This subsystem evaluates real
repository patch generation and verification across three dimensions while
reusing `QueryService` / `CogentRuntime`, immutable trial artifacts, and
append-only regrading:

- **Outcome**: 7-stage resolution funnel (`execution_completed` → `patch_non_empty` →
  `patch_applied` → `test_patch_applied` / anti-tamper guard → `tests_collected` →
  `FAIL_TO_PASS` → `PASS_TO_PASS` → `resolved`), failure buckets, planned delivery
  rate, scoring coverage, `pass@k`/`pass^k`, and Gold Patch file localization alignment.
  Supports dual verification modes: exporting `predictions.jsonl` and importing official
  `swebench.harness.run_evaluation` reports (`official_swebench`), or running the built-in
  isolated Git + pytest + JUnit XML verifier (`local_pytest`).
- **Trajectory**: deterministic `trajectory_diagnostics` covering **Tool Selection**
  (semantic roles `locate`/`read`/`edit`/`verify`, execution success rate, shell file
  bypass & blind-edit anti-patterns), **Parameter Evaluation** (schema/path validity,
  `EditFile` match rate, target localization recall/precision), and **Execution Path**
  (`LOCATE → READ → REPRODUCE → EDIT → VERIFY` phases, read-before-edit rate,
  inferred verification attempts after editing, oscillation/loop detection, non-gating adherence score).
- **Performance**: granular per-attempt **Tokens** (input, cached input, output,
  thoughts, cache hit rate, failed-attempt token waste, `tokens_per_resolved_task`),
  segmented **Latency** (E2E, LLM calls, streaming TTFT, per-role tool time, orchestration
  overhead, separate verifier time, quantiles with sample count), and **Cost** via the
  versioned price table ([price_table.json](../ai_agent_platform/evaluation/price_table.json),
  `GET /api/v1/evals/pricing`) with optional billing overrides (`billing_actual`); unpriced
  models or missing token splits stay `null` rather than zero.

Use `--post-edit-verification off|observe|enforce` (default `off`) for new runs.
The [paired experiment guide](swebench/README.md) explains how to freeze B/C
inputs and compare the reports under `regrades/<report_hash>/`.
`verification_v1` separates final-revision evidence, independent patch scores
and timely delivery. It includes all-trial costs alongside the existing
efficiency comparison for pairs solved by both arms.

```bash
.venv/bin/python evals/run_swebench_evals.py verify-oracles
.venv/bin/python evals/run_swebench_evals.py run \
  --dataset evals/swebench/sample_instances.json \
  --output /tmp/cogent-swebench-smoke \
  --verifier local_pytest
```

The bundled 3-instance `evals/swebench/sample_instances.json` suite validates
plumbing, isolation, anti-cheat test checking, and 3D reporting offline; it is
not an official SWE-bench Lite / Verified leaderboard score.
