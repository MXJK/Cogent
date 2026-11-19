"""Offline reference/negative validation. No Agent/provider calls or human labels."""
import argparse
from collections import Counter
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ai_agent_platform.evaluation.tasks import grade_task, load_task_suite, task_hash
from ai_agent_platform.evaluation.task_verifier import verify_program


def reference_evidence(case):
    return [{"path": path, "content": content} for path, content in case["fixture_files"].items()]


def reference_interactions(case):
    return [{"step": index, "status": step["status"], "response": step["response"], "matched": True}
            for index, step in enumerate(case.get("interaction_script", []))]


def verify():
    suite = load_task_suite()
    references = json.loads((Path(__file__).parent / 'p3/references.json').read_text())
    reports = []
    for case in suite.cases:
        reference = references[case["id"]]
        inputs = dict(answer=reference["answer"], evidence=reference_evidence(case),
                      final_files=reference["final_files"], interactions=reference_interactions(case),
                      execution_status=case["oracle"].get("terminal_statuses", ["completed"])[0])
        positive = grade_task(case, **inputs)
        empty = grade_task(case, **{**inputs, "answer": ""})
        oracle = case["oracle"]
        baseline = verify_program(case["fixture_files"], oracle) if oracle["kind"] == "program" else None
        baseline_valid = baseline is None or all(
            (test["status"] != "passed" if test["group"] == "FAIL_TO_PASS" else test["status"] == "passed")
            for test in baseline["results"])
        broken = dict(inputs)
        if oracle["kind"] == "facts":
            broken["answer"] = json.dumps({"facts": [{**fact, "value": "reversed-or-invented"} for fact in oracle["facts"]]})
        elif oracle["kind"] == "abstention":
            broken["answer"] = json.dumps({"abstain": True, "reason": "insufficient_evidence", "facts": [{"value": "invented"}]})
        elif oracle["kind"] == "program":
            broken["final_files"] = {**reference["final_files"], oracle["path"]: ""}
        else:
            broken["interactions"] = []
        negative = grade_task(case, **broken)
        passed = positive["status"] == "passed" and empty["task_success"] is False and negative["task_success"] is False and baseline_valid
        reports.append({"id": case["id"], "split": case["split"], "category": case["category"],
                        "task_hash": task_hash(case), "review_status": case["review"]["status"],
                        "reference": positive, "empty_answer": empty["status"], "broken": negative["status"],
                        "baseline": baseline, "baseline_contract_valid": baseline_valid, "passed": passed})
    return {"suite_id": suite.suite_id, "mode": "offline_oracle_verification", "agent_execution": False,
            "human_review_complete": all(case["review"]["status"] == "approved" for case in suite.cases),
            "split_counts": dict(Counter(case["split"] for case in suite.cases)),
            "passed": all(report["passed"] for report in reports), "cases": reports}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--json-output', type=Path)
    args = parser.parse_args()
    report = verify()
    if args.json_output:
        args.json_output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    print(f"Task oracle verification: {sum(case['passed'] for case in report['cases'])}/{len(report['cases'])}; human_review_complete={report['human_review_complete']}")
    for case in report['cases']:
        if not case['passed']:
            print(case['id'], case['reference']['status'], case['baseline'])
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
