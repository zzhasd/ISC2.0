"""Prepare, audit and reproduce the ISC113 reference pool."""

import argparse
import json
import os
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from isc113.common import freeze, read, save

from .audit import judge_dialogue, verified_pilot_report
from .backend import ReviewConnectionError, ReviewError, UsageLimitError, next_quota_retry, read_rate_limits
from .inputs import WORK, load_packet, prepare, source_hashes
from .rubric import PROTOCOL


def run_batch(work, manifest, ids, args, pilot):
    phase = 'pilot' if pilot else 'production'
    completed = {did for did in ids if (work / 'adjudication' / did / 'complete.json').is_file()}
    failures = {}
    quota = None
    status_path = work / f'{phase}_status.json'
    previous_failures = set(read(status_path)['failures']) if status_path.is_file() else set()
    remaining = sorted((did for did in ids if did not in completed), key=lambda did: did not in previous_failures)
    if completed:
        print(f'{phase} resume {len(completed)}/{len(ids)} from completed checkpoints', flush=True)
    save(status_path, {'expected': len(ids), 'completed': sorted(completed), 'failures': failures})
    with ThreadPoolExecutor(max_workers=args.workers) as executor:
        for round_number in range(2):
            transient = []
            futures = {executor.submit(judge_dialogue, work, manifest, did, args.codex, pilot): did for did in remaining}
            for future in as_completed(futures):
                did = futures[future]
                if future.cancelled():
                    continue
                try:
                    future.result()
                    completed.add(did)
                    failures.pop(did, None)
                    print(f'{phase} {len(completed)}/{len(ids)} {did}', flush=True)
                except Exception as exc:
                    failures[did] = f'{type(exc).__name__}: {exc}'
                    print(f'{phase} ERROR {did} {failures[did]}', flush=True)
                    if isinstance(exc, ReviewConnectionError):
                        transient.append(did)
                    if isinstance(exc, UsageLimitError) and quota is None:
                        quota = exc
                        for pending in futures:
                            pending.cancel()
                save(status_path, {'expected': len(ids), 'completed': sorted(completed), 'failures': failures})
            if quota or not transient or round_number == 1:
                break
            remaining = sorted(transient)
            print(f'{phase} retrying {len(remaining)} dialogues with connection failures from checkpoints', flush=True)
            time.sleep(45)
    if quota:
        raise UsageLimitError(f'{phase}: waiting for the Codex quota window') from quota
    if failures:
        raise SystemExit(f'{phase}: {len(failures)} incomplete dialogues; see {phase}_status.json, rerun to resume')


def wait_for_quota(work, command):
    try:
        limits = read_rate_limits(command)
    except (ReviewError, OSError) as exc:
        print(f'Unable to read the quota window; retrying after a delay: {exc}', flush=True)
        limits = {}
    now = time.time()
    retry_at = next_quota_retry(limits, now)
    state = {'status': 'waiting', 'checked_at': now, 'retry_at': retry_at}
    path = work / 'quota_wait.json'
    save(path, state)
    local_reset = datetime.fromtimestamp(retry_at, timezone(timedelta(hours=8))).isoformat(timespec='seconds')
    print(f'Quota reached; checkpoints saved. Next attempt {local_reset}.', flush=True)
    while True:
        remaining = retry_at - time.time()
        if remaining <= 0:
            break
        time.sleep(min(60, remaining))
    save(path, dict(state, status='retrying'))


@contextmanager
def audit_lock(work):
    lock = work / 'audit.lock'
    try:
        with lock.open('x', encoding='utf-8') as handle:
            handle.write(str(os.getpid()))
    except FileExistsError as exc:
        raise SystemExit(f'Audit already has a lock at {lock}; verify PID {lock.read_text()} before removing a stale lock.') from exc
    try:
        yield
    finally:
        lock.unlink()


def run_audit(work, manifest, args):
    with audit_lock(work):
        report_path = work / 'pilot_report.json'
        pilot_ids = tuple(read(report_path)) if report_path.exists() else tuple(manifest['pilot'])
        if report_path.exists():
            freeze(report_path, verified_pilot_report(work, manifest, pilot_ids))
        else:
            by_size = sorted(pilot_ids, key=lambda did: -len(load_packet(work, manifest, did)['a']['candidates']))
        started = {did for did in manifest['packets']
                   if (work / 'adjudication' / did / 'primary' / 'A00.json').exists()}
        production_ids = sorted(set(manifest['packets']) - set(pilot_ids), key=lambda did: (did not in started, did))
        while True:
            try:
                if not report_path.exists():
                    run_batch(work, manifest, [by_size[-1], *by_size[:-1]], args, pilot=True)
                    freeze(report_path, verified_pilot_report(work, manifest, pilot_ids))
                if not args.pilot_only:
                    print(f'Production queue: {len(production_ids)} dialogues after {len(pilot_ids)} accepted pilot dialogues',
                          flush=True)
                    run_batch(work, manifest, production_ids, args, pilot=False)
                return
            except UsageLimitError as exc:
                if not args.wait_for_quota:
                    raise SystemExit(str(exc)) from exc
                wait_for_quota(work, args.codex)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--work', type=Path, default=WORK)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('prepare')
    audit = commands.add_parser('audit')
    audit.add_argument('--workers', type=int, choices=range(1, 4), default=3)
    audit.add_argument('--codex', default='codex')
    audit.add_argument('--pilot-only', action='store_true')
    audit.add_argument('--publish', action='store_true')
    audit.add_argument('--wait-for-quota', action='store_true')
    accept = commands.add_parser('accept-pilot')
    accept.add_argument('dialogues', nargs='+')
    commands.add_parser('status')
    commands.add_parser('score')
    commands.add_parser('verify')
    args = parser.parse_args()
    work = args.work.resolve()
    if args.command == 'prepare':
        manifest = prepare(work)
        freeze(work / 'protocol.json', PROTOCOL)
        print(json.dumps(manifest['inventory'], sort_keys=True))
        return
    manifest = read(work / 'manifest.json')
    if args.command == 'status':
        report_path = work / 'pilot_report.json'
        pilot_ids = set(read(report_path)) if report_path.exists() else set(manifest['pilot'])
        complete = {did for did in manifest['packets'] if (work / 'adjudication' / did / 'complete.json').exists()}
        checkpoints = Counter()
        for path in (work / 'adjudication').glob('*/*/*.json'):
            if '.invalid.' not in path.name:
                checkpoint_type = path.stem.split('_')[0]
                if checkpoint_type[:1] in ('A', 'M'):
                    checkpoint_type = checkpoint_type[0]
                checkpoints[checkpoint_type] += 1
        failures = {}
        for phase in ('pilot', 'production'):
            filename = work / f'{phase}_status.json'
            if filename.exists():
                failures.update({key: value for key, value in read(filename)['failures'].items() if key not in complete})
        quota_path = work / 'quota_wait.json'
        quota = read(quota_path) if quota_path.exists() and (work / 'audit.lock').exists() else None
        print(json.dumps({'complete': len(complete), 'pilot_complete': len(complete & pilot_ids),
                          'pilot_expected': len(pilot_ids), 'pilot_accepted': report_path.exists(),
                          'production_complete': len(complete - pilot_ids),
                          'expected': manifest['inventory']['dialogues'], 'checkpoints': checkpoints,
                          'failures': failures, 'quota': quota,
                          'published': (work / 'delivery' / 'delivery_manifest.json').exists()},
                         sort_keys=True))
        return
    freeze(work / 'protocol.json', PROTOCOL)
    if source_hashes() != manifest['sources']:
        raise SystemExit('The original exports or dialogues differ from the frozen input manifest.')
    if args.command == 'accept-pilot':
        with audit_lock(work):
            report = verified_pilot_report(work, manifest, args.dialogues)
            freeze(work / 'pilot_report.json', report)
            save(work / 'pilot_status.json', {'expected': len(report), 'completed': sorted(report), 'failures': {}})
        print(f'Accepted {len(args.dialogues)} independently reviewed pilot dialogues.', flush=True)
    elif args.command == 'audit':
        if args.publish and args.pilot_only:
            parser.error('--publish requires the full audit')
        run_audit(work, manifest, args)
        if args.publish:
            from .score import deliver
            deliver(work, manifest)
            deliver(work, manifest, verify_only=True)
    else:
        from .score import deliver
        deliver(work, manifest, verify_only=args.command == 'verify')


if __name__ == '__main__':
    main()
