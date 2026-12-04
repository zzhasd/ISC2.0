"""Align SCEPTER inference to the read-only ISC113 v3 reference snapshot."""

import argparse
import getpass
import json
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from zipfile import ZipFile

from . import SCEPTER as scepter
from . import evaluate_agentic_evidence as review
from .client import Client
from .common import BASE, digest, filehash, freeze, read, run_folder, save, validate_input
from .reference_pool.__main__ import audit_lock
from .reference_pool.score import score_dialogue, summarize


HISTORICAL = run_folder(scepter.METHOD)
ROOT = run_folder('scepter_v1_frozen_review')


class RecoveryClient(Client):
    """Use a separate request after an exhausted stage, preserving failed attempts."""

    def call(self, name, payload, validate):
        try:
            return super().call(name, payload, validate)
        except RuntimeError as error:
            if str(error) != 'Attempt limit exceeded: ' + name or self.stop.is_set():
                raise
        messages = [dict(message) for message in payload['messages']]
        messages[0]['content'] += (
            '\nEarlier responses failed output validation. Follow the requested JSON contract exactly. '
            'Return every requested ID once and use only the allowed values.'
        )
        if '/audit/' in name or '/second/' in name:
            messages[0]['content'] += (
                ' Each decision must include all nine keys in checks: subject, relation, object, time, '
                'quantity, location, polarity, modality, detail. Assign every key one of '
                'supported, weak, unknown, conflict, na, including non-applicable fields.'
            )
        return super().call(name + '/format_recovery', dict(payload, messages=messages), validate)


def prepare(items, source):
    ids = list(dict.fromkeys(row['dialogue_id'] for row in review.csv_rows(review.published('counts'))))
    manifest = read(review.WORK / 'manifest.json')
    review.verify(len(ids) == 100 and ids == sorted(ids), 'Unexpected published dialogue scope')
    review.verify(filehash(source) == manifest['sources']['inputs/dailydialog.json'], 'A-only source changed')
    review.verify(read(review.WORK / 'protocol.json') == review.PROTOCOL, 'Frozen protocol changed')
    names = ['manifest.json', 'protocol.json', *(name for did in ids for name in review.frozen_paths(did))]
    snapshot = {
        'sha256': {name: filehash(review.WORK / name) for name in names},
        'packet_digests': {did: manifest['packets'][did] for did in ids},
        'published_files': {kind: filehash(review.published(kind)) for kind in ('counts', 'metrics', 'summary')},
        'a_only_input_sha256': filehash(source),
        'dialogue_order': 'first occurrence in published counts (lexicographic dialogue ID)',
    }
    for did in ids:
        packet, _ = review.load_frozen(did, snapshot)
        review.verify(packet['a']['turns'] == items[did]['visible_turns'], f'A-only turns differ: {did}')
    scope = {'dialogue_ids': ids}
    for name, data in [('frozen_snapshot.json', snapshot), ('scope.json', scope)]:
        path = ROOT / name
        if path.exists():
            value = read(path)
            review.verify(all(value.get(key) == expected for key, expected in data.items()), f'{name} changed')
        else:
            freeze(path, data)
    return ids, manifest, read(ROOT / 'frozen_snapshot.json'), scope


def baseline(size, ids, manifest, snapshot):
    out = ROOT / f'baseline-{size}'
    review.write_baselines(ROOT, manifest, snapshot, ids, size)
    protocol = out / 'protocol_metrics'
    protocol.mkdir(exist_ok=True)
    rows = []
    for did in ids:
        packet, sealed = review.load_frozen(did, snapshot)
        rows.extend(score_dialogue(packet, sealed['result'], manifest['configs'])[2])
    summarize(manifest['configs'], rows, protocol)
    review.verify_snapshot(snapshot)


def protocol_scores(size, ids):
    output = ROOT / f'scoring-{size}' / 'protocol_metrics'
    output.mkdir(exist_ok=True)
    with ZipFile(ROOT / f'scoring-{size}.zip') as archive:
        configs = json.loads(archive.read('manifest.json'))['configs']
        rows = []
        for did in ids:
            packet_path, result_path = review.frozen_paths(did)
            packet = json.loads(archive.read(packet_path))
            sealed = json.loads(archive.read(result_path))
            rows.extend(score_dialogue(packet, sealed['result'], configs)[2])
    summarize(configs, rows, output)


def infer(size, ids, items, scope, snapshot, history, workers, prompt_key, retry_exhausted=False):
    binding = {'method': scepter.METHOD, 'model': scepter.MODEL, 'scope_sha256': digest(scope),
               'source_sha256': snapshot['a_only_input_sha256'], 'scepter_manifest_sha256': digest(history)}
    freeze(ROOT / 'inference_config.json', binding)
    completed = {}
    missing = []

    def record(did, prediction, origin):
        review.verify(prediction['item_id'] == items[did]['item_id'] and prediction['dialogue_id'] == did
                      and prediction['method'] == scepter.METHOD, f'Prediction identity mismatch: {did}')
        freeze(ROOT / 'predictions' / f'{did}.json', {'prediction': prediction,
               'binding': digest([binding, items[did]]), 'result_hash': digest(prediction), 'origin': origin})
        return origin

    for did in ids:
        item_hash = digest(items[did])
        path = ROOT / 'predictions' / f'{did}.json'
        historical = HISTORICAL / 'dialogues' / f'{item_hash}.json'
        if path.exists():
            prior = read(path)
            completed[did] = record(did, prior['prediction'], prior['origin'])
        elif historical.exists():
            prior = read(historical)
            review.verify(prior['input_hash'] == item_hash and prior['manifest_hash'] == digest(history),
                          f'Historical checkpoint binding mismatch: {did}')
            completed[did] = record(did, prior['prediction'], 'scepter_v1')
        else:
            missing.append(did)

    def status(failures):
        save(ROOT / f'inference_status_{size}.json', {'completed': completed,
             'missing': [did for did in ids if did not in completed], 'failures': failures})

    status({})
    print(f'Inference checkpoints matched: {len(completed)}/{size}', flush=True)
    if not missing:
        return
    key = os.environ.get('QWEN_API_KEY') or os.environ.get('DASHSCOPE_API_KEY')
    if not key and prompt_key:
        key = getpass.getpass('DashScope API key (hidden): ').strip()
    if not key:
        raise SystemExit('Set QWEN_API_KEY or DASHSCOPE_API_KEY in the process environment, or use --prompt-key.')

    attempts = ROOT / 'attempts.jsonl'
    if not attempts.exists():
        selected = {items[did]['item_id'] for did in scope['dialogue_ids']}
        historical_rows = []
        with (HISTORICAL / 'attempts.jsonl').open(encoding='utf-8') as original:
            for line in original:
                row = json.loads(line)
                if row['logical_name'].split('/scepter_v1/', 1)[0] in selected:
                    historical_rows.append(row)
        finished = {row['attempt_id'] for row in historical_rows if row['event'] == 'complete'}
        excluded = []
        with attempts.with_suffix('.tmp').open('w', encoding='utf-8') as staging:
            for row in historical_rows:
                if row['attempt_id'] in finished:
                    staging.write(json.dumps(row, ensure_ascii=False) + '\n')
                else:
                    excluded.append({key: row[key] for key in ('logical_name', 'task_id', 'attempt_id')})
        freeze(ROOT / 'attempt_seed_exclusions.json', {
            'reason': 'The original run has no completed response for these requests. This run starts fresh requests.',
            'requests': excluded,
        })
        attempts.with_suffix('.tmp').replace(attempts)
    client_type = RecoveryClient if retry_exhausted else Client
    client = client_type(key, ROOT.name)
    failures = {}
    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {executor.submit(scepter.pipeline, client, items[did]): did for did in missing}
        for future in as_completed(futures):
            did = futures[future]
            try:
                prediction, trace = future.result()
                freeze(ROOT / 'inference_traces' / f'{did}.json', trace)
                completed[did] = record(did, prediction, 'aligned_inference')
            except Exception as error:
                failures[did] = f'{type(error).__name__}: {error}'.replace(key, '[REDACTED]')
            status(failures)
            print(f'Inference {len(completed)}/{size}, failures={len(failures)}: {did}', flush=True)
    if failures:
        raise SystemExit(f'{len(failures)} incomplete dialogues; see inference_status_{size}.json')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase', choices=('baseline', 'infer', 'evaluate', 'run'))
    parser.add_argument('--size', type=int, choices=(50, 100), default=50)
    parser.add_argument('--workers', type=int, choices=range(1, 5), default=3)
    parser.add_argument('--codex', default='codex')
    parser.add_argument('--prompt-key', action='store_true')
    parser.add_argument('--wait-for-quota', action='store_true')
    parser.add_argument('--retry-exhausted', action='store_true')
    parser.add_argument('--reuse-review-from', help='A prior completed review of the same frozen snapshot')
    args = parser.parse_args()
    source = BASE / 'inputs' / 'dailydialog.json'
    source_items = [validate_input(item) for item in read(source)]
    items = {item['dialogue_id']: item for item in source_items}
    history = read(HISTORICAL / 'scepter_manifest.json')
    review.verify(history['input_sha256'] == digest(source_items) and history['ablation'] == 'full'
                  and history['source_sha256'] == filehash(scepter.__file__) and history['model'] == scepter.MODEL
                  and history['client_sha256'] == filehash(BASE / 'client.py')
                  and history['inference_sha256'] == filehash(BASE / 'inference.py'), 'SCEPTER provenance changed')
    ids, manifest, snapshot, scope = prepare(items, source)
    ids = ids[:args.size]
    if args.size == 100:
        review.verify(read(ROOT / 'scoring-50' / 'comparison.json')['expansion_gate_passed'],
                      'The 50-dialogue expansion gate has not passed')
    if args.phase in ('infer', 'run'):
        with audit_lock(ROOT):
            infer(args.size, ids, items, scope, snapshot, history, args.workers, args.prompt_key, args.retry_exhausted)
    if args.phase in ('baseline', 'run'):
        baseline(args.size, ids, manifest, snapshot)
    if args.phase in ('evaluate', 'run'):
        prior = run_folder(args.reuse_review_from) if args.reuse_review_from else None
        review.evaluate(ROOT, args.size, args.codex, min(args.workers, 3), args.wait_for_quota, prior_root=prior)
        protocol_scores(args.size, ids)


if __name__ == '__main__':
    main()
