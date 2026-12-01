"""Run ELARA v1.3 on the original 298 A-only records with a Token Plan key."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from getpass import getpass
from importlib.util import module_from_spec, spec_from_file_location
import os
from pathlib import Path
import sys
import time

HERE = Path(__file__).resolve().parent
if __package__ in (None, ''):
    sys.path.insert(0, str(HERE.parent))

from isc113 import common
from isc113.client import Client

ALGORITHM = HERE / 'ELARA-v1.3.py'
FROZEN_INPUT = HERE / 'agd_eval_20261106' / 'frozen_inputs' / 'dailydialog.json'
TOKEN_PLAN_URL = 'https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1/chat/completions'
KEY_ENV = 'ELARA_TOKEN_PLAN_API_KEY'
DEFAULT_RUN = 'elara_v1_3_final'
DRAFT_SHA256 = '93b51cc6dd7982debf95997f2282d8e79c4e44aa88013d5094dd5b756bb056b8'

spec = spec_from_file_location('isc113.elara_v1_3', ALGORITHM)
algorithm = module_from_spec(spec)
spec.loader.exec_module(algorithm)


def api_key():
    key = os.getenv(KEY_ENV)
    if not key and sys.stdin.isatty():
        key = getpass('阿里云 Token Plan 密钥：').strip()
    if not key:
        raise RuntimeError(f'Set {KEY_ENV} to the new Token Plan key')
    return key


def prediction_path(run, item):
    return run / 'predictions' / (item['dialogue_id'] + '__A_to_B.json')


def read_draft(draft_run, item):
    """Reuse only a completed A-only draft produced by the same four stages."""
    path = prediction_path(draft_run, item)
    deadline = time.monotonic() + 150
    while not path.is_file():
        if (draft_run / 'inference_errors.json').is_file() or time.monotonic() >= deadline:
            return None
        time.sleep(2)
    prediction, = common.read(path)
    trace = common.read(draft_run / 'diagnostics' / path.name)
    if prediction['item_id'] != item['item_id'] or trace['api_task_ids'] != prediction['task_ids']:
        raise ValueError(f'Mismatched draft artifacts: {path}')
    return prediction, trace


def infer(records, run_id, workers, draft_run=None):
    run = common.run_folder(run_id)
    pending = [item for item in records if not prediction_path(run, item).is_file()]
    print(f'Inference: {len(records) - len(pending)}/{len(records)} ready', flush=True)
    if not pending:
        return []
    key = api_key()
    client = Client(key, run_id=run_id, url=TOKEN_PLAN_URL)

    def work(item):
        draft = read_draft(draft_run, item) if draft_run else None
        if draft is None:
            prediction, trace = algorithm.pipeline(client, item)
        else:
            prediction, trace = algorithm.complete_draft(client, item, *draft)
            trace['draft_run'] = draft_run.name
        path = prediction_path(run, item)
        common.save(run / 'diagnostics' / path.name, trace)
        common.save(path, [prediction])

    errors = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        jobs = {pool.submit(work, item): item for item in pending}
        for done, future in enumerate(as_completed(jobs), 1):
            try:
                future.result()
            except Exception as error:
                did = jobs[future]['dialogue_id']
                message = f'{type(error).__name__}: {error}'.replace(key, '[REDACTED]')
                errors.append({'dialogue_id': did, 'error': message})
                print(f'Inference failed {did}: {message}', flush=True)
                if client.stop.is_set():
                    for job in jobs:
                        job.cancel()
                    break
            if done % 10 == 0 or done == len(jobs):
                print(f'Inference: {done}/{len(jobs)} processed, {len(errors)} failed', flush=True)
    return errors


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-id', default=DEFAULT_RUN)
    parser.add_argument('--workers', type=int, default=12)
    parser.add_argument('--limit', type=int, help='Process the first N dialogues and resume later.')
    parser.add_argument('--draft-run-id', help='Reuse the four-stage v1.3 development draft.')
    args = parser.parse_args()
    if args.workers < 1 or (args.limit is not None and not 1 <= args.limit <= 298):
        parser.error('Expected positive workers and limit between 1 and 298')

    records = common.read(FROZEN_INPUT)
    if len(records) != 298 or len({item['dialogue_id'] for item in records}) != 298:
        raise ValueError('Expected 298 unique frozen dialogues')
    for item in records:
        common.validate_input(item)
    run = common.run_folder(args.run_id)
    manifest = {
        'method': algorithm.METHOD,
        'version': algorithm.VERSION,
        'model': algorithm.MODEL,
        'algorithm_sha256': common.filehash(ALGORITHM),
        'v1_dependency_sha256': common.filehash(HERE / 'ELARA-v1.py'),
        'inputs_sha256': common.filehash(FROZEN_INPUT),
        'scope_count': len(records),
        'reference_access_during_inference': False,
        'endpoint': TOKEN_PLAN_URL,
        'temperature': 0,
        'enable_thinking': True,
        'thinking_budget': 512,
        'max_tokens': 4096,
    }
    draft_run = common.run_folder(args.draft_run_id) if args.draft_run_id else None
    if draft_run is not None:
        draft_manifest = common.read(draft_run / 'method_manifest.json')
        if draft_manifest != dict(manifest, algorithm_sha256=DRAFT_SHA256):
            raise ValueError('Draft run does not match the expected A-only development build')
        manifest['draft_run'] = draft_run.name
        manifest['draft_algorithm_sha256'] = DRAFT_SHA256
    common.freeze(run / 'method_manifest.json', manifest)
    common.freeze(run / 'inputs.json', records)

    errors = infer(records[:args.limit], args.run_id, args.workers, draft_run)
    error_name = 'inference_subset_errors.json' if args.limit is not None else 'inference_errors.json'
    common.save(run / error_name, errors)
    predictions = []
    for item in records:
        path = prediction_path(run, item)
        if not path.is_file():
            continue
        row, = common.read(path)
        if row.get('method') != algorithm.METHOD or any(
            row.get(k) != item[k] for k in ('item_id', 'dialogue_id', 'direction', 'dataset')
        ):
            raise ValueError(f'Invalid prediction file: {path}')
        predictions.append(row)
    print(f'Inference complete for {len(predictions)}/298 dialogues', flush=True)
    if len(predictions) == len(records):
        common.freeze(run / 'exports' / 'dailydialog.json', predictions)
    return int(bool(errors) or (args.limit is None and len(predictions) != len(records)))


if __name__ == '__main__':
    raise SystemExit(main())
