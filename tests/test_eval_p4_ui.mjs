import assert from 'node:assert/strict';
import vm from 'node:vm';
import { readRuntimeSource } from './frontend_runtime_source.mjs';

const context = vm.createContext({});
vm.runInContext(readRuntimeSource(), context);
const elements = new Map(['eval-quality-summary','eval-comparison-result','eval-case-list','eval-case-summary'].map(id => [id,{innerHTML:'',textContent:''}]));
context.document = {getElementById:id=>elements.get(id)};
context.detail = {
  suite_id:'cogent_tasks_v1', manifest:{task_metadata:{x:{review_status:'pending'}}},
  experiment_report:{status:'incomplete',observed_trials:2,planned_trials:10,scoring_coverage:.2,
    task_success_rate:1,delivery_success_rate:.2,execution_errors:0,grading_errors:0,
    safety:{violation_count:null,coverage:.2,proposal_warning_trials:1},k:3,
    pass_power_k:null,pass_at_k:null,k_eligible_tasks:0,task_count:5,
    first_delivery_success_rate:.1,successful_deliveries_after_provider_retry:1,retry_measurement_coverage:.2,
    tokens:{total:null,known:12},cost:{agent:null,judge:0,environment:null,total:null}},
};
vm.runInContext('renderExperimentReport(detail)',context);
const html = elements.get('eval-quality-summary').innerHTML;
assert.match(html,/incomplete/);assert.match(html,/20.0%/);assert.match(html,/当前保守交付率/);
assert.match(html,/总量未知/);assert.match(html,/人工审阅待完成/);
assert.doesNotMatch(html,/综合改善/);
context.report = {status:'incomparable',reason:'<dataset_hash_mismatch>'};
vm.runInContext('renderPairedComparison(report)',context);
assert.match(elements.get('eval-comparison-result').innerHTML,/&lt;dataset_hash_mismatch&gt;/);
context.artifact = {case:{message:'<script>bad</script>'}, status_body:{result:{answer:'<img src=x onerror=bad>'}},
  fixture_files:{'file.txt':'before'},final_files:{'file.txt':'after'},model_attempts:[{total_tokens:null}]};
const evidence = vm.runInContext('renderTrialArtifact(artifact)',context);
assert.match(evidence,/&lt;script&gt;/);assert.match(evidence,/before/);assert.match(evidence,/after/);
assert.doesNotMatch(evidence,/<img /);
context.detail = {run_id:'r',total_cases:10,passed_cases:0,cases:[{case_id:'x',trial_id:'trial_1',artifact_hash:'h',passed:false,grading_status:'unscored',metrics:{},constraints:[]}]};
vm.runInContext('renderEvalCases(detail)',context);
assert.match(elements.get('eval-case-list').innerHTML,/unscored/);
assert.match(elements.get('eval-case-list').innerHTML,/data-eval-artifact="trial_1"/);
console.log('P4 incomplete coverage, comparison reason, unscored status and escaped artifact passed');
