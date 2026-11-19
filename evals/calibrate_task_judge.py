"""Recompute diagnostic Judge calibration from frozen, independently labeled JSON."""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ai_agent_platform.evaluation.judge import calibrate
from ai_agent_platform.evaluation.tasks import load_task_suite


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--samples', type=Path, default=Path(__file__).parent / 'p3/judge_samples.json')
    parser.add_argument('--judgments', type=Path, required=True)
    args = parser.parse_args()
    result = calibrate(json.loads(args.samples.read_text()), json.loads(args.judgments.read_text()),
                       tuning_ids=load_task_suite().case_ids)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
