"""Run ELARA v1.2 inference and append to the immutable ISC113 AGD pool."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from getpass import getpass
from importlib.util import module_from_spec, spec_from_file_location
import json as jsonlib
import os

import requests

from . import common
from .client import Client
from .inference import decode

algorithm_spec = spec_from_file_location(
    f'{__package__}._elara_v1_2', common.BASE / 'ELARA-v1.2.py',
)
algorithm = module_from_spec(algorithm_spec)
algorithm_spec.loader.exec_module(algorithm)
ENDPOINT = 'https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1/chat/completions'
INPUTS = common.BASE / 'agd_eval_20261106' / 'frozen_inputs' / 'dailydialog.json'
BASELINE = 'elara_evidence_lattice_v1'
NAME = 'ELARA v1.2'
METRICS = {
    'P_raw': 'P_raw',
    'R_full': 'R_full',
    'R_E1_full': 'E1 Recall',
    'R_E2_full': 'E2 Recall',
    'slot_coverage': 'Slot Coverage',
    'useful_yield': 'Useful Yield',
}
IDENTITY = ('item_id', 'dialogue_id', 'direction', 'dataset')


class StreamSession(requests.Session):
    """Present streamed replies in the same format the inference ledger expects."""

    def post(self, url, *, json, **kwargs):
        payload = dict(json, stream=True, stream_options={'include_usage': True})
        with super().post(url, json=payload, stream=True, **kwargs) as response:
            if response.status_code != 200:
                _ = response.content
                return response
            parts, usage, finish = [], {}, None
            for line in response.iter_lines():
                if not line.startswith(b'data:'):
                    continue
                data = line[5:].strip()
                if data == b'[DONE]':
                    break
                chunk = jsonlib.loads(data)
                if 'error' in chunk:
                    raise ValueError('Provider returned a streaming error')
                if chunk.get('usage'):
                    usage = chunk['usage']
                for choice in chunk.get('choices', []):
                    parts.append(choice.get('delta', {}).get('content') or '')
                    finish = choice.get('finish_reason') or finish
            response._content = jsonlib.dumps({
                'choices': [{'finish_reason': finish, 'message': {'content': ''.join(parts)}}],
                'usage': usage,
            }, ensure_ascii=False).encode('utf-8')
            response._content_consumed = True
            return response


def schema_recovery(payload):
    repair = (
        '\nFORMAT: Return only one JSON object. Preserve all input IDs. '
        'When a replacement requires a B claim, use B as the grammatical '
        "subject or start with B's. State A-to-B actions from B's side, "
        'such as B was offered or B was told.'
    )
    messages = [
        dict(payload['messages'][0], content=payload['messages'][0]['content'] + repair),
        *payload['messages'][1:],
    ]
    return dict(payload, messages=messages)


class InferenceClient(Client):
    def call(self, name, payload, validate):
        try:
            return super().call(name, payload, validate)
        except RuntimeError as error:
            if str(error) != 'Attempt limit exceeded: ' + name:
                raise
        # Revalidate complete archived replies before spending a new request.
        tid = common.digest({'logical_name': name, 'payload': payload})
        for row in self.rows:
            if (row['task_id'] == tid and row['event'] == 'complete'
                    and row.get('http_status') == 200 and not row.get('valid')):
                try:
                    result = validate(decode(row['body']))
                except (ValueError, TypeError, KeyError, IndexError, AttributeError):
                    continue
                self.local.replayed.append(tid)
                return result, tid
        return super().call(name + '/schema_recovery', schema_recovery(payload), validate)


def run_parallel(items, function, workers, label, stop, directory):
    errors = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        jobs = {pool.submit(function, item): item['dialogue_id'] for item in items}
        for done, job in enumerate(as_completed(jobs), 1):
            if not job.cancelled():
                try:
                    job.result()
                except Exception as error:
                    errors[jobs[job]] = f'{type(error).__name__}: {error}'
                    if len(errors) <= 6:
                        print(f'{label} {jobs[job]}: {errors[jobs[job]]}', flush=True)
            if stop.is_set():
                for pending in jobs:
                    pending.cancel()
            if done % 10 == 0 or done == len(jobs):
                print(f'{label}: {done}/{len(jobs)}, errors={len(errors)}', flush=True)
    common.save(directory / f'{label}_errors.json', errors)
    if errors:
        raise RuntimeError(f'{label} incomplete: {len(errors)} failed dialogues')


def prediction_path(run, item):
    return run / 'predictions' / f"{item['dialogue_id']}__A_to_B.json"


def infer(records, run, key, workers):
    client = InferenceClient(key, run_id=run.name, url=ENDPOINT)

    def work(item):
        if not hasattr(client.local, 'session'):
            client.local.session = StreamSession()
        client.local.replayed = []
        prediction, diagnostics = algorithm.pipeline(client, item)
        diagnostics['schema_replay_task_ids'] = client.local.replayed
        path = prediction_path(run, item)
        common.save(run / 'diagnostics' / path.name, diagnostics)
        common.freeze(path, [prediction])

    pending = [item for item in records if not prediction_path(run, item).exists()]
    print(f'Inference remaining: {len(pending)}/{len(records)}', flush=True)
    run_parallel(pending, work, workers, 'inference', client.stop, run)
    predictions = []
    for item in records:
        row, = common.read(prediction_path(run, item))
        if row['method'] != algorithm.METHOD or any(row[field] != item[field] for field in IDENTITY):
            raise ValueError(f'Invalid prediction identity for {item["item_id"]}')
        if any(not algorithm.v1.valid_evidence(claim['evidence'], item['visible_turns']) for claim in row['claims']):
            raise ValueError(f'Nonliteral evidence for {item["item_id"]}')
        predictions.append(row)
    common.freeze(run / 'exports' / 'dailydialog.json', predictions)


def prepare_evaluation(run, key):
    from .agd_append_1sc_20261123 import evaluate as shared

    work = run / 'agd'
    shared.WORK = shared.append.ROOT = shared.append.WORK = work
    shared.transport.ROOT = shared.transport.WORK = work
    shared.SNAPSHOT = work / 'frozen' / 'baseline'
    shared.RECON = algorithm.METHOD
    shared.METHODS = {algorithm.METHOD: NAME}
    shared.transport.MODEL = algorithm.REVIEW_MODEL
    shared.transport.URL = ENDPOINT
    os.environ['DASHSCOPE_API_KEY'] = key  # required by the existing isolated AGD transport
    return shared, shared.prepare()


def bind_evaluation_dialogue(shared, dialogue, item, prediction):
    did = item['dialogue_id']
    if item['visible_turns'] != dialogue['visible_turns']:
        raise ValueError(f'Frozen A input differs for {did}')
    if prediction['method'] != algorithm.METHOD or any(prediction[k] != item[k] for k in IDENTITY):
        raise ValueError(f'Invalid prediction identity for {did}')
    agd = shared.agd
    known = {c['id'] for c in dialogue['pred_candidates']}
    novel = {}
    for i, claim in enumerate(prediction['claims']):
        text = claim['claim']
        cid = 'p_' + agd.stable_hash({'did': did, 'text': agd.clean_claim(text)})[:14]
        if cid not in known:
            novel.setdefault(cid, {'id': cid, 'claim': text})
        dialogue['predictions'].append({
            'id': f'{algorithm.METHOD}:{i}', 'algorithm': algorithm.METHOD,
            'claim': text, 'candidate_id': cid,
        })
    dialogue['append_candidates'] = sorted(novel.values(), key=lambda row: row['id'])
    dialogue['pred_candidates'].extend(dialogue['append_candidates'])
    common.freeze(shared.WORK / 'bindings' / f'{did}.json', {
        'prediction_sha256': common.digest(prediction),
    })


def evaluate(records, run, key, workers):
    shared, base = prepare_evaluation(run, key)
    work, agd = shared.WORK, shared.agd
    by_id = {row['dialogue_id']: row for row in common.read(run / 'exports' / 'dailydialog.json')}
    if (len(records) != 298 or len(by_id) != 298 or set(by_id) != set(base['dialogues'])
            or {item['dialogue_id'] for item in records} != set(by_id)):
        raise ValueError('AGD requires all 298 frozen dialogues')
    for item in records:
        did = item['dialogue_id']
        bind_evaluation_dialogue(shared, base['dialogues'][did], item, by_id[did])

    base['methods'].update(shared.METHODS)
    base['prediction_counts'][algorithm.METHOD] = sum(len(row['claims']) for row in by_id.values())
    common.freeze(work / 'data.json', base)
    common.freeze(work / 'token_plan_judge.json', {
        'endpoint': ENDPOINT,
        'historical_model_id': 'qwen3.8-max-0902',
        'requested_model_id': algorithm.REVIEW_MODEL,
        'existing_candidate_judgments_reused': True,
    })

    pending = [item for item in records if not (work / 'complete' / f"{item['dialogue_id']}.json").exists()]
    print(f'AGD judging remaining: {len(pending)}/{len(records)}', flush=True)
    run_parallel(
        pending,
        lambda item: shared.append.process(item['dialogue_id'], base['dialogues'][item['dialogue_id']]),
        workers, 'agd_judging', shared.transport.STOP, run,
    )
    for did in by_id:
        old = agd.read(agd.path_for(shared.SNAPSHOT, 'pred', did))['items']
        if agd.read(agd.path_for(work, 'pred', did))['items'][:len(old)] != old:
            raise ValueError(f'Existing grounding changed for {did}')
    shared.append.score()

    summary = common.read(work / 'results' / 'summary.json')
    metrics = {}
    for metric, label in METRICS.items():
        before, after = summary[BASELINE][metric], summary[algorithm.METHOD][metric]
        metrics[label] = {'baseline': before, 'v1_2': after, 'delta_pp': (after - before) * 100}
        print(f'{label}: {before:.2%} -> {after:.2%} ({(after - before) * 100:+.2f} pp)', flush=True)
    passed = all(entry['v1_2'] > entry['baseline'] for entry in metrics.values())
    common.save(work / 'results' / 'v1_2_comparison.json', {
        'all_six_strictly_improved': passed, 'metrics': metrics,
        'frozen_facts': 1630, 'dialogues': 298,
        'judge_model_id_requested': algorithm.REVIEW_MODEL,
    })
    print(f'All six strictly improved: {passed}', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-id', default='elara_v1_2')
    parser.add_argument('--workers', type=int, default=24)
    parser.add_argument('--judge-workers', type=int, default=18)
    parser.add_argument('--limit', type=int, help='Smoke test the first N dialogues using a separate run ID')
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--infer-only', action='store_true')
    modes.add_argument('--evaluate-only', action='store_true')
    args = parser.parse_args()
    if min(args.workers, args.judge_workers) < 1:
        parser.error('Worker counts must be positive')
    if args.limit is not None and (not args.infer_only or not 1 <= args.limit < 298):
        parser.error('--limit requires --infer-only and a count in 1..297')

    run = common.run_folder(args.run_id)
    records = common.read(INPUTS)
    if len(records) != 298 or len({item['dialogue_id'] for item in records}) != 298:
        raise ValueError('Unexpected frozen input scope')
    records = [common.validate_input(item) for item in records[:args.limit]]
    manifest = {
        'method': algorithm.METHOD,
        'version': algorithm.VERSION,
        'proposal_model': algorithm.MODEL,
        'review_model': algorithm.REVIEW_MODEL,
        'endpoint': ENDPOINT,
        'scope_count': len(records),
        'input_sha256': common.digest(records),
        'algorithm_sha256': common.filehash(algorithm.__file__),
        'upstream_algorithm_sha256': common.filehash(algorithm.v1.__file__),
        'inference_uses_frozen_judgments': False,
    }
    manifest_path = run / 'method_manifest.json'
    archive = run / 'initial_algorithm.py'
    if manifest_path.exists() and archive.exists() and common.read(manifest_path) != manifest:
        initial_hash = common.filehash(archive)
        common.freeze(manifest_path, dict(manifest, algorithm_sha256=initial_hash))
        common.freeze(run / 'schema_recovery_manifest.json', {
            'initial_algorithm_sha256': initial_hash,
            'updated_algorithm_sha256': manifest['algorithm_sha256'],
            'change': 'Accept relational claims explicitly involving B and isolate invalid repairs',
            'prompts_changed': False,
        })
    else:
        common.freeze(manifest_path, manifest)
    common.freeze(run / 'inputs.json', records)
    key = (os.getenv('TOKEN_PLAN_API_KEY') or getpass('Token Plan API key (hidden): ')).strip()
    if not key:
        parser.error('TOKEN_PLAN_API_KEY is required')
    if not args.evaluate_only:
        infer(records, run, key, args.workers)
    if not args.infer_only:
        evaluate(records, run, key, args.judge_workers)


if __name__ == '__main__':
    main()
