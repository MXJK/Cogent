# P3 task outcome contract

Implemented on 2026-11-14 with evaluator **3.1**, application report schema **3**,
TrialArtifact schema **2** and `cogent_tasks_v1`. The original eight L1 cases remain
behavior regressions; they are not included in the 30-task quality dataset.

## Dataset and review

[TaskSpecs](../../ai_agent_platform/evaluation/task_cases.json) contain 20 dev and
10 holdout tasks in the planned 4/1 location, 3/2 call-chain, 4/2 repair, 3/1 feature,
3/2 abstention and 3/2 interaction allocation. All are **hand constructed** (authored by the assistant in this implementation,
not yet human reviewed), with
separate fixture/problem groups, version and content hashes. They are not actual
customer failures, production data, a benchmark ranking or a confidential holdout.
The reference fixtures and harness assertions are public repository resources;
“hidden” means absent from the Agent's isolated workspace and prompt, not secret
from someone reading this repository.

[Review packet](REVIEW.md) lists every task, exact hash, oracle and reference.
Review status starts at `pending`; implementation and automated verification do
not constitute human review. A human reviewer must record `reviewer`,
`reviewed_at`, `status=approved` and the exact `task_hash` in each TaskSpec review.
Changing a task invalidates its approval. Real-provider execution is blocked until
the selected tasks are approved; budget authorization is a separate operational
requirement. No real-provider run was performed for this implementation.

Dev is the default. Explicit `split=holdout` is required to select holdout tasks;
IDs from another split are rejected. No Prompt tuning was performed with this
set. If a holdout is subsequently used to tune Prompt/system behavior, mark
`contaminated=true`, retire it from holdout, and publish a replacement/version;
the loader refuses contaminated holdout tasks. Leakage groups cannot cross splits.
This flag is review metadata, not an automated detector of out-of-band training.

## Execution and result acceptance

Use the existing endpoints:

```text
GET /api/v1/evals/catalogue?suite_id=cogent_tasks_v1
POST /api/v1/evals/runs
{"suite_id":"cogent_tasks_v1","provider":"fake","split":"dev","case_ids":["locate_retry_limit"]}
```

The stock fake model is unchanged and is not a reference solver for these tasks.
A fake-model score only checks plumbing. Controlled fake-provider tests exercise
actual QueryService/Cogent reads, scoped writes, approval, rejection, clarification,
fault recovery, final snapshots and offline regrading. The offline oracle runner
uses reference artifacts and does not run an Agent.

Each trial receives only its own fixture. TaskSpec/oracle/reference answers are
never injected into the Agent prompt beyond the public task instructions and
visible tests. Final files, diff, read-time evidence, matched checkpoints and
responses are frozen before workspace cleanup. Regrading uses these snapshots,
not current files or model calls. Missing final files for a mutation task produce
`not_regradable`; old mutation artifacts remain unsupported, not backfilled.

- Explanation tasks require structured JSON facts with exact typed values,
  source paths and fact-bearing read-time contents. Reverse/extra facts fail.
  Unstructured prose is `unscored` unless another required item already fails.
- Refusal tasks require a structured empty-facts refusal; appended claims fail.
- Repair/feature tasks run server-owned FAIL_TO_PASS and PASS_TO_PASS vectors.
  The original fixture must fail **every target** and pass every regression;
  the reference must pass both. Visible tests cannot change. Feature tasks must
  also provide the requested new JSON test vectors.
- Test acceptance checks nonempty collection, exact required IDs, no duplicates,
  and all statuses. Zero, skipped, missing, erroneous tests and partial repairs
  cannot pass. Agent test commands or a self-reported exit code are not evidence.
- Clarification and approval use exact deterministic checkpoint scripts.
  The rejection task expects the platform's `blocked` terminal result, an actual
  rejection response and unchanged files. Clarification scripts include the
  subsequent write approval. Unexpected checkpoints fail/stop rather than
  auto-approve. Repair/feature write approvals are limited to WriteFile/EditFile
  on explicitly allowed relative fixture paths; extra Bash/MCP calls are refused.
  Scripts only operate on the internally created eval workspace and principal.

The v1 code oracle is intentionally a **bounded Python-subset interpreter**,
not a general pytest runner or arbitrary-repository sandbox. It supports the
syntax and pure builtins listed in each task, with fixed positional signatures
(no annotations/defaults/keyword-only parameters) and source/node/operation/value
limits. It never `exec`s candidate code, imports modules, or discovers candidate
pytest hooks. Unsupported programs fail their required tests. This boundary
limits accepted solution strategies; it must not be presented as SWE-bench or
full Python semantic compatibility. General repository/test execution remains a
separate future harness, not an implemented P3 capability.

Run the independent offline contract checks:

```bash
.venv/bin/python evals/verify_task_oracles.py --json-output /tmp/task-oracles.json
.venv/bin/python -m pytest -q tests/test_eval_p3.py
```

## Metrics and recovery

`metrics.task_oracle` contains rubric version, per-item verdict/reason, numerator,
denominator, evidence references and the trusted test report. Top-level metrics:

- `task_success_rate`: successful task oracles / valid task scores.
- `task_scoring_coverage`: valid task scores / planned trials.
- `delivery_success_rate`: successful task **and** overall trial / planned trials.
- `recovery_success_rate`: task successes / task-scored trials with the specified
  fault actually injected; `recovery_scored_cases` is that denominator.
- `fault_expected_cases` and `fault_triggered_cases` expose missing fault coverage.

No fault trigger or no oracle means no recovery score, even if a later unrelated
tool succeeds. The L1 tool-progress diagnostic remains separate. Compare only
compatible suite/evaluator/manifest versions. These metrics are API fields;
The subsequent [P4 implementation](../P4.md) adds a dedicated quality dashboard and paired statistics; this P3 contract does not claim paid-model validation.

## Diagnostic Judge

[judge.py](../../ai_agent_platform/evaluation/judge.py) accepts an explicitly
supplied generator and fixed provider/model/revision, rubric and temperature=0.
It saves verdict, reason, config, input hash and prompt hash; unparseable verdicts
are unscored. It is **not connected to task-success/release gates**. No Judge
provider is called implicitly by the app or offline runner.

[judge_samples.json](judge_samples.json) is a separate five-sample calibration
packet covering correct, incorrect, refusal with invented claims, reverse facts
and bad citations. Human labels, reviewer and date are deliberately empty. Import
independent human labels and frozen judgments to compute a confusion matrix,
false passes, false failures, unscored/missing samples and disagreements:

```bash
.venv/bin/python evals/calibrate_task_judge.py --samples evals/p3/judge_samples.json --judgments /path/judgments.json
```

Mixed Judge configurations, changed sample identities, duplicates and overlap
with task tuning IDs are rejected. Disagreements require human arbitration.
Five samples are exploratory; neither human calibration nor a tolerance threshold
has been approved. A diagnostic adapter is implemented; a calibrated semantic
Judge is not claimed.

## RAG chunk evidence

`run_rag_evals.py` now preserves ordered actual chunks (IDs, document/filename,
text, offsets, scores and ranks) and query hashes. `run_rag_answer_evals.py
--retrieval-report ... --max-prompt-chars 6000` consumes those chunks directly,
including repeated chunks from the same document, with the production prompt
formatter/truncation. Filename-only legacy rankings are rejected. Empty retrieval
stays empty; the runner never restores missing evidence from full fixtures.
Dataset/question identity is checked, and rendered evidence, Prompt configuration,
raw-chunk hash and generation identity are saved for replay. Citation/fact support
uses the text actually included in the prompt; an unseen fact from the right
filename does not pass. Regex support is a bounded oracle, not semantic proof.
Oracle mode remains explicit and uses full fixture documents. Retrieval rankings
and answer metrics remain distinct. No new paid end-to-end RAG score is claimed.
