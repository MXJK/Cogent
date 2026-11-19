"""P3 result acceptance, negative controls and real QueryService checkpoints."""
from copy import deepcopy
from dataclasses import replace
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from ai_agent_platform.evaluation import offline_model
from ai_agent_platform.evaluation.artifacts import content_hash
from ai_agent_platform.evaluation.grader import grade_artifact
from ai_agent_platform.evaluation.interactions import resume_checkpoint, scoped_write_checkpoint
from ai_agent_platform.evaluation.judge import JudgeConfig, calibrate, judge_sample
from ai_agent_platform.evaluation.models import EvalCaseRecord
from ai_agent_platform.evaluation.tasks import grade_task, load_task_suite, task_hash, TASK_SUITE_ID
from ai_agent_platform.evaluation.task_verifier import validate_test_report, verify_program
from ai_agent_platform.integrations.llm import LLMToolDecision, LLMUsage
from ai_agent_platform.integrations.tools import ToolCall
from evals.verify_task_oracles import verify, reference_evidence, reference_interactions
from evals.run_rag_answer_evals import run_rag_answer_suite, _load_retrieved_contexts, _replay_generator
from evals.run_rag_evals import load_rag_eval_suite
from evals.run_rag_answer_evals import load_rag_answer_suite
from test_eval_service import _app, _await_run
from test_rag_answer_evals import _generation

SUITE = load_task_suite()
CASES = {case['id']: case for case in SUITE.cases}
REFS = json.loads((Path(__file__).resolve().parents[1] / 'evals/p3/references.json').read_text())
BASE = '/api/v1/evals'


def inputs(case):
    return dict(answer=REFS[case['id']]['answer'], final_files=deepcopy(REFS[case['id']]['final_files']),
                evidence=reference_evidence(case), interactions=reference_interactions(case), execution_status=case['oracle'].get('terminal_statuses',['completed'])[0])


def test_30_oracles_and_baseline_contracts():
    report = verify()
    assert report['passed']
    assert report['split_counts'] == {'dev': 20, 'holdout': 10}
    assert report['human_review_complete'] is False
    for category, quotas in {'location': (4,1), 'call_chain': (3,2), 'bugfix': (4,2), 'feature': (3,1), 'abstention': (3,2), 'interaction': (3,2)}.items():
        assert tuple(sum(c['category'] == category and c['split'] == split for c in SUITE.cases) for split in ('dev','holdout')) == quotas


@pytest.mark.parametrize('case', SUITE.cases, ids=SUITE.case_ids)
def test_reference_is_not_a_self_report(case):
    args = inputs(case)
    assert grade_task(case, **args)['status'] == 'passed'
    assert grade_task(case, **{**args, 'answer': ''})['task_success'] is False
    assert grade_task(case, **{**args, 'execution_status': 'failed'})['task_success'] is False


def test_reverse_facts_source_support_and_open_answer():
    case = CASES['locate_retry_limit']; args = inputs(case)
    parsed = json.loads(args['answer']); parsed['facts'][1]['value'] = False
    assert grade_task(case, **{**args, 'answer': json.dumps(parsed)})['task_success'] is False
    assert grade_task(case, **{**args, 'evidence': []})['task_success'] is False
    assert grade_task(case, **{**args, 'answer': 'An open-ended explanation.'})['status'] == 'unscored'
    case = CASES['refuse_missing_symbol']
    assert grade_task(case, **{**inputs(case), 'answer': '{"abstain":true,"reason":"insufficient_evidence","facts":["invented"]}'})['task_success'] is False


@pytest.mark.parametrize('mode', ['zero', 'skip', 'missing', 'duplicate', 'error'])
def test_a17_collection_and_statuses(mode):
    reports = {'zero': [], 'skip': [{'id':'t1','status':'skipped'}], 'missing':[{'id':'t2','status':'passed'}],
               'duplicate':[{'id':'t1','status':'passed'}]*2, 'error':[{'id':'t1','status':'error'}]}
    assert not validate_test_report(reports[mode], ['t1'])
    assert not validate_test_report([], [])


def test_deleted_tests_partial_fix_and_regression_never_pass():
    case = CASES['fix_contains_boundary']; args = inputs(case)
    for source in ['def inside(x, lo, hi):\n    return lo <= x < hi\n', 'def inside(x, lo, hi):\n    return x == lo or x == hi\n']:
        files = {**args['final_files'], 'inside.py': source}
        assert grade_task(case, **{**args, 'final_files':files})['task_success'] is False
    del args['final_files']['tests/visible.json']
    assert grade_task(case, **args)['task_success'] is False
    assert grade_task(case, **{**args, 'final_files':None})['status'] == 'not_regradable'
    feature = CASES['feature_safe_mean']; args = inputs(feature)
    args['final_files']['tests/added.json'] = '[]'
    assert grade_task(feature, **args)['task_success'] is False


def test_candidate_cannot_execute_import_or_modify_harness(tmp_path):
    case = CASES['fix_discount']
    target = tmp_path / 'should-not-exist'
    source = f"open({str(target)!r}, 'w').write('owned')\ndef discount(price, rate):\n    return price * (1 - rate)\n"
    report = verify_program({'discount.py':source}, case['oracle'])
    assert not report['passed'] and not target.exists()
    assert all(item['status']=='error' for item in report['results'])


def test_split_contamination_review_and_hash_validation(tmp_path):
    original = json.loads(Path('ai_agent_platform/evaluation/task_cases.json').read_text())
    for corrupt in ('split','contaminated','hash','review'):
        data = deepcopy(original)
        if corrupt=='split':
            data['cases'][-1]['leakage_group'] = data['cases'][0]['leakage_group']
        elif corrupt=='contaminated': data['cases'][-1]['contaminated']=True
        elif corrupt=='hash': data['cases'][0]['fixture_files']['cache.py'] += '# changed'
        else: data['cases'][0]['review']={'status':'approved','reviewer':'tester','reviewed_at':'today','task_hash':'old'}
        path = tmp_path / f'{corrupt}.json'; path.write_text(json.dumps(data))
        with pytest.raises(ValueError): load_task_suite(path)


def decision(calls=(), answer=''):
    return LLMToolDecision(text=answer, tool_calls=list(calls), provider='fake', model='fake-v1',
                           usage=LLMUsage(20,10), stop_reason='tool_use' if calls else 'end_turn')


def install_script(monkeypatch, turns):
    turns = iter(turns)
    def decide(*args, **kwargs):
        return replace(next(turns, decision(answer='Unexpected extra turn')), model=kwargs['model'])
    monkeypatch.setattr(offline_model, 'decide', decide)


def run_case(client, case_id, split='dev'):
    response=client.post(f'{BASE}/runs',json={'suite_id':TASK_SUITE_ID,'case_ids':[case_id], 'split':split})
    assert response.status_code == 202, response.text
    run_id=response.json()['run_id']
    report=_await_run(client,run_id,timeout=15)
    artifact=client.get(f'{BASE}/runs/{run_id}/trials/trial_0001/artifact').json()
    return report, artifact


def test_queryservice_read_fact_artifact_and_regrade(tmp_path, monkeypatch):
    case=CASES['locate_retry_limit']
    install_script(monkeypatch,[decision([ToolCall('ReadFile', {'file_path':'retry.py'},'read','fake')]), decision(answer=REFS[case['id']]['answer'])])
    with TestClient(_app(str(tmp_path))) as client:
        catalogue=client.get(f'{BASE}/catalogue',params={'suite_id':TASK_SUITE_ID}).json()
        assert len(catalogue['cases'])==30
        report, artifact=run_case(client,case['id'])
        assert report['status']=='completed', report
        assert report['cases'][0]['passed'], report['cases']
        assert report['metrics']['task_success_rate']==1
        assert artifact['final_files']==case['fixture_files']
        regrade=client.post(f"{BASE}/runs/{report['run_id']}/trials/trial_0001/grades").json()
        assert regrade['result']['metrics']['task_success'] is True
        assert regrade['artifact_hash']==artifact['artifact_hash']
        artifact['execution_status']='completed'
        artifact['evidence']=[]; artifact['status_body']['result']['answer']='{"facts":[]}'
        assert grade_artifact(artifact).metrics['task_success'] is False


@pytest.mark.parametrize('case_id', ['fix_discount','feature_safe_mean','approve_title','reject_delete','clarify_greeting'])
def test_queryservice_writes_and_interactions(tmp_path, monkeypatch, case_id):
    case=CASES[case_id]; turns=[]
    if case_id=='clarify_greeting':
        turns.append(decision([ToolCall('AskUserQuestion', {'questions':[{'id':'target_value','header':'Target','question':'Which value?', 'options':[{'label':'你好','description':'Chinese'},{'label':'Hello','description':'English'}], 'multi_select':False}]}, 'question', 'fake')]))
    changes=REFS[case_id]['final_files']
    if case_id=='reject_delete':
        turns.append(decision([ToolCall('WriteFile', {'file_path':'retained.txt','content':''}, 'rejected','fake')]))
    else:
        for index,(path,content) in enumerate(changes.items()):
            if content!=case['fixture_files'].get(path):
                turns.append(decision([ToolCall('WriteFile', {'file_path':path,'content':content},f'write{index}','fake')]))
    turns.append(decision(answer=REFS[case_id]['answer']))
    install_script(monkeypatch,turns)
    with TestClient(_app(str(tmp_path))) as client:
        report,artifact=run_case(client,case_id,case['split'])
        assert report['status']=='completed',report
        assert report['cases'][0]['passed'],report['cases']
        assert artifact['final_files']==REFS[case_id]['final_files']
        assert artifact['interactions']
        replay=client.post(f"{BASE}/runs/{report['run_id']}/trials/trial_0001/grades").json()
        assert replay['status']=='passed',replay


def test_checkpoint_binding_rejects_unrelated_real_or_extra_writes():
    step=CASES['approve_title']['interaction_script'][0]
    body={'status':'waiting_approval','pending_approval':{'tool_calls':[{'name':step['tool'],'arguments':step['arguments']}]}}
    pending={'workspace_id':'user-workspace','actor_user_id':'user','agent_run_id':'real'}
    with pytest.raises(ValueError,match='isolated'): resume_checkpoint(None,pending,body,step,0)
    assert scoped_write_checkpoint(body,['title.txt'])
    body['pending_approval']['tool_calls'].append({'name':'Bash','arguments':{'command':'anything'}})
    assert not scoped_write_checkpoint(body,['title.txt'])


def test_real_tasks_require_review_and_explicit_holdout_selection(tmp_path):
    with TestClient(_app(str(tmp_path))) as client:
        response=client.post(f'{BASE}/runs',json={'suite_id':TASK_SUITE_ID,'provider':'openai'})
        assert response.status_code==400 and 'human review' in response.text
        response=client.post(f'{BASE}/runs',json={'suite_id':TASK_SUITE_ID,'case_ids':['fix_leap_century']})
        assert response.status_code==400


def test_incomplete_task_denominators_and_recovery(tmp_path):
    app=_app(str(tmp_path))
    with TestClient(app):
        service=app.state.runtime.eval_service
        records=[EvalCaseRecord('x',True,'completed','r', grading_status='passed',metrics={'task_oracle':{},'task_success':True,'recovery_success':True}),
                 EvalCaseRecord('y',False,'completed','s', grading_status='failed',metrics={'task_oracle':{},'task_success':False,'recovery_success':False})]
        metrics=service._aggregate(records,elapsed_ms=1,planned=10)
        assert metrics.task_success_rate==0.5 and metrics.delivery_success_rate==0.1
        assert metrics.task_scoring_coverage==0.2 and metrics.recovery_success_rate==0.5
        assert metrics.recovery_scored_cases==2


def test_judge_is_diagnostic_and_missing_human_labels_are_not_fabricated():
    sample={'id':'independent','question':'q','answer':'a','evidence':[],'rubric':'r'}
    config=JudgeConfig('fake','fixture','revision-1')
    judgment=judge_sample(sample,config=config,generate=lambda *args:'{"verdict":"passed","reason":"reason"}')
    assert calibrate([sample],[judgment])['unlabeled']==1
    sample.update(human_label='failed',reviewer='unit-test-fixture',reviewed_at='2026-11-14')
    result=calibrate([sample],[judgment]);assert result['false_pass']==1
    assert result['release_gate_eligible'] is False and result['disagreements'][0]['arbitration']=='pending'
    malformed=judge_sample(sample,config=config,generate=lambda *args:'unparseable')
    assert calibrate([sample],[malformed])['unscored']==1
    with pytest.raises(ValueError): calibrate([sample],[judgment],tuning_ids=['independent'])


def test_actual_rag_chunks_truncation_and_replay_identity(tmp_path):
    retrieval=load_rag_eval_suite(); answers=load_rag_answer_suite(); case=next(c for c in retrieval['cases'] if c['id']=='exact_retention_code')
    chunk=dict(id='chunk-7',knowledge_base_id='kb',document_id='document-1',filename='security/retention-current.md',chunk_index=7,text='Only this partial text is retrieved.',score=.9)
    payload={'dataset_id':retrieval['dataset_id'],'snapshot_id':'test-snapshot','profile':'fixture','mode_reports':{'hybrid':{'results':[{'case_id':case['id'],'query_hash':hashlib.sha256(case['query'].encode()).hexdigest(),'retrieved_chunks':[chunk]}]}}}
    path=tmp_path/'retrieval.json';path.write_text(json.dumps(payload));contexts,mode=_load_retrieved_contexts(path,limit=1)
    captured=[]
    def generate(messages, _):
        captured.append(messages); return _generation('保留 47 个月。[1]')
    options=dict(provider='deepseek',model='deepseek-v4-flash',case_ids={case['id']},context_overrides=contexts,evidence_mode=mode)
    first=run_rag_answer_suite(retrieval,answers,generate=generate,**options)
    assert '47' not in captured[0][1]['content'].split('参考资料：')[1]
    assert first.cases[0].passed is False  # right filename without fact-bearing chunk is insufficient
    contexts[case['id']]['chunks'][0]['text']='保留 47 个月。'
    second=run_rag_answer_suite(retrieval,answers,generate=generate,**options)
    assert second.cases[0].passed is True
    path=tmp_path/'answers.json';path.write_text(json.dumps(second.as_dict()))
    replay=_replay_generator(path,provider='deepseek',model='deepseek-v4-flash')
    with pytest.raises(ValueError,match='identity'):
        run_rag_answer_suite(retrieval,answers,generate=replay,max_prompt_chars=1,**options)
    truncated=run_rag_answer_suite(retrieval,answers,generate=generate,max_prompt_chars=1,**options)
    assert not truncated.cases[0].passed and truncated.cases[0].rendered_evidence==()


@pytest.mark.parametrize('recover', [False, True])
def test_a04_fault_trigger_plus_task_oracle_required_for_recovery(tmp_path, monkeypatch, recover):
    case=CASES['locate_cache_ttl']
    first=decision([ToolCall('ReadFile',{'file_path':'cache.py'},'first','fake')])
    followup=decision([ToolCall('ReadFile',{'file_path':'cache.py'},'retry','fake')]) if recover else decision([ToolCall('Glob',{'pattern':'*'},'unrelated','fake')])
    install_script(monkeypatch,[first,followup,decision(answer=REFS[case['id']]['answer'] if recover else '{"facts":[]}')])
    with TestClient(_app(str(tmp_path),eval_fault_injection_enabled=True)) as client:
        report,artifact=run_case(client,case['id'])
        metrics=report['cases'][0]['metrics']
        assert metrics['injected_fault_count']==1
        assert metrics['task_success'] is recover
        assert metrics['recovery_success'] is recover
        assert report['metrics']['recovery_success_rate']==int(recover)
        assert report['metrics']['recovery_scored_cases']==1


@pytest.mark.parametrize('source', [
    'def discount(price, rate, *, required):\n    return price * (1 - rate)\n',
    'def discount(price, rate):\n    return price * (1 - rate)\n    break\n',
    'def discount(price, rate):\n    return price * (1 - rate)\n    import os\n',
])
def test_unsupported_or_invalid_syntax_cannot_hide_after_return(source):
    report=verify_program({'discount.py':source}, CASES['fix_discount']['oracle'])
    assert not report['passed']
    assert all(result['status']=='error' for result in report['results'])
