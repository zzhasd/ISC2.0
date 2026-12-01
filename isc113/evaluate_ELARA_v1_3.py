"""Append ELARA v1.3 to the original AGD-Eval scoring view."""

from __future__ import annotations

import argparse
from importlib import import_module
import os
import sys

if __package__:
    from .run_ELARA_v1_3 import DEFAULT_RUN, HERE, TOKEN_PLAN_URL, algorithm, api_key, common
else:
    from run_ELARA_v1_3 import DEFAULT_RUN, HERE, TOKEN_PLAN_URL, algorithm, api_key, common

REFERENCE_METHOD = 'elara_evidence_lattice_v1'
JUDGE_MODEL = 'qwen3.8-max'
BASELINE_JUDGE_MODEL = 'qwen3.8-max-0902'
METRICS = ('P_raw', 'R_full', 'R_E1_full', 'R_E2_full', 'slot_coverage', 'useful_yield')


def configure(run_id):
    # Use the established frozen-pool append implementation with an isolated
    # output root. Keep its prompts, batching, calibration and scoring intact.
    source = common.run_folder(run_id)
    sys.path.insert(0, str(HERE / 'agd_append_elara_v1_1_20261123'))
    append = import_module('append_eval')
    append.a.METHODS.pop(append.METHOD)
    append.METHOD = algorithm.METHOD
    append.NAME = 'ELARA v1.3'
    append.a.METHODS[append.METHOD] = append.NAME
    append.SOURCE = source
    append.ROOT = source / 'agd_frozen_eval'
    append.WORK = append.ROOT / 'work'
    append.a.MODEL_DEFAULT = JUDGE_MODEL
    append.transport.ROOT = append.ROOT
    append.transport.WORK = append.WORK
    append.transport.MODEL = JUDGE_MODEL
    append.transport.URL = TOKEN_PLAN_URL
    return append


def compare(append):
    summary = common.read(append.WORK / 'results' / 'summary.json')
    baseline, candidate = summary[REFERENCE_METHOD], summary[algorithm.METHOD]
    rows = {
        key: {'v1': baseline[key], 'v1_3': candidate[key], 'delta': candidate[key] - baseline[key]}
        for key in METRICS
    }
    common.save(append.WORK / 'results' / 'v1_3_vs_v1.json', {
        'metrics': rows,
        'all_six_improved': all(row['delta'] > 0 for row in rows.values()),
        'baseline_judge_model': BASELINE_JUDGE_MODEL,
        'candidate_judge_request_model': JUDGE_MODEL,
        'pool_facts': candidate['denom_pool'],
        'dialogues': candidate['n_dialogues'],
    })
    for metric, row in rows.items():
        print(f"{metric:16} {row['v1']:.2%} -> {row['v1_3']:.2%} ({row['delta'] * 100:+.2f} pp)")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['prepare', 'judge', 'score', 'all'])
    parser.add_argument('--run-id', default=DEFAULT_RUN)
    parser.add_argument('--workers', type=int, default=16)
    args = parser.parse_args()
    if args.workers < 1:
        parser.error('Expected positive workers')
    append = configure(args.run_id)
    if args.action in ('prepare', 'all'):
        append.prepare(inference_revision=algorithm.VERSION, extra_source_files=())
        common.freeze(append.ROOT / 'judge_endpoint.json', {
            'endpoint': TOKEN_PLAN_URL,
            'requested_model': JUDGE_MODEL,
            'baseline_model': BASELINE_JUDGE_MODEL,
            'model_mapping': 'Token Plan alias for the baseline snapshot, confirmed by the user',
        })
    if args.action in ('judge', 'all'):
        os.environ['DASHSCOPE_API_KEY'] = api_key()
        args.limit = args.dialogue_ids = None
        append.judge(args)
    if args.action in ('score', 'all'):
        append.score()
        compare(append)


if __name__ == '__main__':
    main()
