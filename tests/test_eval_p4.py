"""P4 denominator, statistics, experiment controls and evidence regression checks."""
from copy import deepcopy
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from ai_agent_platform.evaluation.artifacts import content_hash
from ai_agent_platform.evaluation.comparison import compare_metrics
from ai_agent_platform.evaluation.models import EvalCaseRecord, EvalRunRecord, EvalSuiteMetrics, utc_now
from ai_agent_platform.evaluation.statistics import repetition_report
from test_eval_service import _app, _await_run


def run(scores=((True, True, False), (False, False, True)), *, run_id='r', planned=3):
    ids = ['a', 'b'][:len(scores)]
    manifest = dict(schema_version=2, analysis_version='paired_tasks_v1', judge_mode='disabled',
                    case_ids=ids, repetitions=planned, profile='locked', dataset_hash='data', fixture_hash='fixture',
                    task_metadata={key: {'category':'test','review_status':'pending'} for key in ids},
                    environment={'source_hash':'source','llm_max_retries':2}, regression_tolerance={})
    cases = tuple(EvalCaseRecord(case_id=key, trial_id=f'trial_{index * len(ids) + pos}', artifact_hash=f'hash{index}{pos}',
                                agent_run_id='agent', passed=scores[pos][index] is True, status='completed',
                                grading_status='passed' if scores[pos][index] else 'failed',
                                metrics={'task_success':scores[pos][index], 'provider_failed_attempts':0,
                                         'execution_contract':{'normalized_prompt_hash':'prompt','tool_schema_hash':'tools','thinking_level':None},
                                         'total_tokens':10, 'known_tokens':10, 'elapsed_ms':20, 'agent_cost_usd':0})
                  for index in range(len(scores[0])) for pos, key in enumerate(ids))
    metrics=EvalSuiteMetrics(pass_rate=.5, invalid_action_rate=0, mean_step_efficiency=1,
                            budget_cap_rate=0, failure_recovery_rate=None, citation_content_accuracy=None,
                            task_success_rate=.5, delivery_success_rate=.5)
    return EvalRunRecord(run_id=run_id, suite_id='cogent_tasks_v1', provider='fake', model='fake-v1',
                         status='completed', started_at=utc_now(), total_cases=planned*len(ids),
                         completed_cases=len(cases), cases=cases, metrics=metrics, manifest=manifest)


def compare(a,b, **kwargs):
    baseline={key:getattr(b,key) for key in ('suite_id','provider','model','evaluator_version','schema_version','run_id')}
    baseline['metrics']=b.metrics.as_dict()
    return compare_metrics(a,baseline,b,**kwargs)


def test_combination_estimators_and_eligible_task_coverage():
    report=repetition_report(run(((True, True, False), (False, False, False))),k=2)
    assert report['tasks'][0]['pass_power_k']==pytest.approx(1/3)
    assert report['tasks'][0]['pass_at_k']==1
    assert report['pass_power_k']==pytest.approx(1/6)
    assert report['pass_at_k']==.5
    assert report['mean_task_success_rate']==pytest.approx(1/3)
    report=repetition_report(run(),k=5)
    assert report['pass_power_k'] is None and report['k_task_coverage']==0


def test_a18_two_of_ten_cannot_silently_claim_100_percent():
    record=run(((True,), (True,)),planned=5)
    report=repetition_report(record)
    assert report['task_success_rate']==1
    assert report['delivery_success_rate']==report['scoring_coverage']==.2
    assert report['status']=='incomplete' and report['pass_power_k'] is None
    assert report['tokens']['total'] is None and report['cost']['total'] is None
    assert compare(record,record)['status']=='incomparable'


def test_error_trials_and_retry_history_remain_in_denominator():
    record=run()
    retry=replace(record.cases[0],metrics={**record.cases[0].metrics,'provider_failed_attempts':1,
                                        'known_tokens':13,'total_tokens':None,'unknown_usage_attempts':1})
    error=replace(record.cases[1],status='timed_out',grading_status='unscored',metrics={'task_success':None})
    record=replace(record,cases=(retry,error,*record.cases[2:]))
    report=repetition_report(record)
    assert report['execution_errors']==1 and report['scoring_coverage']==pytest.approx(5/6)
    assert report['successful_deliveries_after_provider_retry']==1
    assert report['first_delivery_success_rate']==pytest.approx(2/6)
    assert report['retry_measurement_coverage']==pytest.approx(5/6)
    assert report['tokens']['total'] is None and report['tokens']['unknown_usage_attempts']==1
    assert report['tokens']['known']==53


def test_paired_cluster_keeps_task_unit_and_traceability():
    reference=run(((False,False,False),(True,True,True)),run_id='reference')
    current=run(((True,True,True),(True,True,True)))
    comparison=compare(current,reference)
    assert comparison['status']=='comparable'
    paired=comparison['paired']
    assert paired['task_count']==2 and paired['difference']==.5
    assert paired['interval_95']==[0,1]
    assert paired['categories']['test']['difference']==.5
    assert paired['pairs'][0]['current_trials'][0]['artifact_hash']
    assert comparison==compare(current,reference)
    assert paired['successful_pair_efficiency']['total_tokens']['paired_trials']==3
    assert compare(run(((True,True,True),)),run(((False,False,False),)))['paired']['interval_95'] is None


@pytest.mark.parametrize('field,reason',[('dataset_hash','dataset_hash_mismatch'),('fixture_hash','fixture_hash_mismatch'),('repetitions','repetitions_mismatch')])
def test_incompatible_experiments_return_explicit_reason(field,reason):
    a=run(); manifest=deepcopy(a.manifest);manifest[field]='changed'
    assert compare(replace(a,manifest=manifest),a)['reason']==reason
    assert compare(replace(a,evaluator_version='other'),a)['reason']=='evaluator_version_mismatch'


def test_only_one_declared_variable_can_change():
    a=run();b=replace(a,provider='test',model='model-B')
    assert compare(b,a)['reason']=='provider_mismatch'
    assert compare(b,a,variable='model')['status']=='comparable'
    manifest=deepcopy(a.manifest);manifest['environment']['llm_max_retries']=3
    b=replace(a,manifest=manifest)
    assert compare(b,a)['reason']=='environment.llm_max_retries_mismatch'
    assert compare(b,a,variable='environment.llm_max_retries')['status']=='comparable'
    manifest=deepcopy(manifest);manifest['environment']['source_hash']='new'
    assert compare(replace(b,manifest=manifest),a,variable='environment.llm_max_retries')['status']=='incomparable'
    assert compare(a,a,variable='model')['reason']=='declared_variable_unchanged_or_missing'


def test_duplicate_trial_missing_task_score_and_legacy_evidence_fail_closed():
    a=run()
    b=replace(a,cases=(a.cases[0],a.cases[0],*a.cases[2:]))
    assert compare(b,a)['reason']=='trial_plan_mismatch'
    b=replace(a,cases=(replace(a.cases[0],metrics={**a.cases[0].metrics,'task_success':None}),*a.cases[1:]))
    assert compare(b,a)['reason']=='task_scoring_incomplete'
    assert compare(replace(a,manifest=None),a)['reason']=='legacy_or_missing_manifest'


def test_low_token_failure_never_reports_combined_improvement():
    reference=run(((True,True,True),(True,True,True)))
    current=run(((False,False,False),(False,False,False)))
    current=replace(current,cases=tuple(replace(item,metrics={**item.metrics,'total_tokens':1}) for item in current.cases))
    report=compare(current,reference)
    assert report['paired']['difference']==-1
    assert report['paired']['successful_pair_efficiency']['total_tokens']['difference'] is None
    assert 'total_tokens' not in report['deltas']


def test_api_repeats_report_and_preserves_frozen_comparison(tmp_path):
    with TestClient(_app(str(tmp_path))) as client:
        response=client.post('/api/v1/evals/runs',json={'suite_id':'cogent_tasks_v1','case_ids':['locate_retry_limit'],'repetitions':3})
        assert response.status_code==202,response.text
        record=_await_run(client,response.json()['run_id'])
        report=client.get(f"/api/v1/evals/runs/{record['run_id']}/report?k=2").json()
        assert report['planned_trials']==3 and len(report['tasks'][0]['trial_refs'])==3
        assert record['experiment_report']['k']==3 and record['manifest']['schema_version']==2
        assert report['cost']['agent']==0 and report['cost']['environment'] is None
        assert record['cases'][0]['metrics']['provider_failed_attempts']==0
        assert client.get(f"/api/v1/evals/runs/{record['run_id']}/report?k=0").status_code==422
        old=record['comparison']
        response=client.post(f"/api/v1/evals/runs/{record['run_id']}/compare",json={'reference_run_id':record['run_id'],'variable':'model'})
        assert response.json()['reason']=='declared_variable_unchanged_or_missing'
        assert client.get(f"/api/v1/evals/runs/{record['run_id']}").json()['comparison']==old


def test_actual_prompt_tool_and_thinking_drift_are_rejected():
    a=run()
    for key in ('normalized_prompt_hash','tool_schema_hash','thinking_level'):
        b=replace(a,cases=(replace(a.cases[0],metrics={**a.cases[0].metrics,
            'execution_contract':{**a.cases[0].metrics['execution_contract'],key:'changed'}}),*a.cases[1:]))
        assert compare(b,a)['reason']==f'execution_contract.{key}_mismatch'


def test_real_queryservice_pair_has_matching_execution_contract(tmp_path, monkeypatch):
    from test_eval_p3 import install_script, decision, REFS
    from ai_agent_platform.integrations.tools import ToolCall
    turns=[]
    for _ in range(6):
        turns.extend([decision([ToolCall('ReadFile',{'file_path':'retry.py'},'read','fake')]),
                      decision(answer=REFS['locate_retry_limit']['answer'])])
    install_script(monkeypatch,turns)
    with TestClient(_app(str(tmp_path))) as client:
        runs=[]
        for _ in range(2):
            response=client.post('/api/v1/evals/runs',json={'suite_id':'cogent_tasks_v1','case_ids':['locate_retry_limit'],'repetitions':3})
            runs.append(_await_run(client,response.json()['run_id']))
        comparison=client.post(f"/api/v1/evals/runs/{runs[1]['run_id']}/compare",json={'reference_run_id':runs[0]['run_id']}).json()
        assert comparison['status']=='comparable',comparison
        assert comparison['paired']['difference']==0
        assert comparison['paired']['successful_pair_efficiency']['total_tokens']['paired_trials']==3
        assert comparison['paired']['interval_95'] is None
        assert runs[1]['experiment_report']['pass_power_k']==1
