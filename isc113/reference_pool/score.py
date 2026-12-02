"""Deterministic backfill, shared-pool metrics and paired bootstrap."""

import csv
import json
import random
import tempfile
from collections import Counter, defaultdict
from itertools import combinations
from pathlib import Path

from isc113.common import filehash, freeze, read, save

from .audit import playback, verified_pilot_report, verify
from .inputs import source_hashes
from .rubric import LEVELS, PROTOCOL


POINTS = PROTOCOL['base_points']
STRICT = {'E1', 'E2'}
REPLICATES = 2000
SEED = 20261201
HEADLINE = {'mean_net_score': ('points', 'raw'),
            'weighted_atomic_recall': ('graded_hit', 'graded_total'),
            'contradiction_rate': ('contradicted', 'raw')}
AGNAMES = {'P_raw': ('strict_raw', 'raw'), 'R_full': ('full_hit', 'facts'),
           'E1_Recall': ('E1_full_hit', 'E1_facts'), 'E2_Recall': ('E2_full_hit', 'E2_facts'),
           'Slot_Coverage': ('strict_slots_hit', 'strict_slots'), 'Useful_Yield': ('core_hit', 'raw')}


def ratio(a, b):
    return a / b if b else None


def full_id(did, local):
    return f'{did}::{local}' if local else None


def grade_prediction(row, review, fields):
    cid = review['candidate_ids'][row['candidate_id']]
    cite = review['citations'][review['cite_ids'][row['citation_id']]]
    graded = []
    for atom_id in review['claim_atoms'][cid]:
        atom = review['atoms'][atom_id]
        decision = review['decisions'][atom_id]
        target = fields.get(decision['target'])
        level = target['level'] if target else None
        grade = decision['match']
        if level == 'E3' and target['status'] == 'unresolved' and row['certainty'] == 'asserted' and not atom['hedged']:
            grade = min(grade, 1)
        severity = decision['contradiction']
        points = -severity if severity else POINTS[level] * grade / 4 if level else 0
        graded.append({'id': atom_id, 'text': atom['text'], 'a_level': atom['level'],
                       'a_evidence': atom['evidence'], 'a_reason': atom['reason'], 'status': decision['status'],
                       'target': decision['target'], 'grade': grade, 'points': points,
                       'severity': severity, 'evidence': decision['evidence'],
                       'evidence_sides': sorted({'A' if span['turn_id'] % 2 else 'B' for span in decision['evidence']}),
                       'reason': decision['reason']})
    conflicts = [atom for atom in graded if atom['severity']]
    central = {atom['text'].casefold() for atom in conflicts if atom['severity'] >= 3}
    severity = 5 if len(central) >= 2 else max((item['severity'] for item in conflicts), default=0)
    points = -severity if severity else sum(atom['points'] for atom in graded) / len(graded)
    citation = dict(cite)
    if citation['support'] == 'sufficient' and row['certainty'] == 'asserted' and any(
            atom['a_level'] == 'E3' and not review['atoms'][atom['id']]['hedged'] for atom in graded):
        citation.update(support='partial', strength_adjustment='The unqualified assertion exceeds the A-only weak evidence.')
    return dict(row, points=points, severity=severity, atoms=graded, citation=citation)


def reference_subset(facts):
    families = {}
    strict = []
    for fact in facts:
        eligible = [a for a in fact['fields'] if a['level'] in STRICT]
        if any(a['core'] for a in eligible):
            strict.append(eligible)
        for field in fact['fields']:
            source = field['source_families']
            if len(source) == 1 and not field['has_legacy_source']:
                families[field['id']] = source[0]
    return strict, families


def score_dialogue(packet, review, configs):
    did = packet['id']
    fields = {a['id']: a for fact in review['facts'] for a in fact['fields']}
    stats = {config: Counter() for config in configs}
    coverage = {config: {} for config in configs}
    strict_coverage = {config: set() for config in configs}
    families_by_candidate = defaultdict(set)
    field_families = defaultdict(set)
    submitted = {row['id']: row['submitted'] for row in packet['a']['citations']}
    seed_candidates = {review['candidate_ids'][row['candidate_id']] for row in packet['private']['legacy']}
    legacy_fields = set()
    predictions = []
    for row in packet['private']['raw']:
        record = grade_prediction(row, review, fields)
        config = record['configuration']
        cite = record['citation']
        cite['submitted'] = submitted[row['citation_id']]
        s = stats[config]
        s['raw'] += 1
        s['points'] += record['points']
        s['strict_raw'] += all(atom['a_level'] in STRICT and atom['status'] not in ('refuted', 'not_b') for atom in record['atoms'])
        s['citation_sufficient'] += cite['support'] == 'sufficient'
        s['citation_invalid'] += cite['structure'] == 'invalid'
        s['citation_partial'] += cite['support'] == 'partial'
        s['citation_none'] += cite['support'] == 'none'
        s['contradicted'] += bool(record['severity'])
        if record['severity']:
            s[f'penalty_{record["severity"]}'] += 1
        alias = review['candidate_ids'][row['candidate_id']]
        families_by_candidate[alias].add(record['family'])
        for atom in record['atoms']:
            grade, target = atom['grade'], atom['target']
            if grade == 4:
                field_families[target].add(record['family'])
                if atom['a_level'] in STRICT and fields[target]['level'] in STRICT:
                    strict_coverage[config].add(target)
            if grade and not record['severity']:
                coverage[config][target] = max(grade, coverage[config].get(target, 0))
            atom['target'] = full_id(did, target)
        predictions.append(record)

    references = []
    for fact in review['facts']:
        enriched = []
        for field in fact['fields']:
            cid_set = set(review['atoms'][field['source']]['from_candidates'])
            for key, decision in review['decisions'].items():
                if decision['target'] == field['id'] and decision['match'] == 4:
                    cid_set.update(review['atoms'][key]['from_candidates'])
            for cid in cid_set:
                field_families[field['id']].update(families_by_candidate[cid])
            if cid_set & seed_candidates:
                legacy_fields.add(field['id'])
            enriched.append(dict(field, source_families=sorted(field_families[field['id']]),
                                 has_legacy_source=field['id'] in legacy_fields, base_points=POINTS[field['level']]))
        references.append(dict(fact, fields=enriched))

    strict, exclusive = reference_subset(references)
    totals = Counter()
    removed_totals = Counter()
    for key, field in fields.items():
        value = POINTS[field['level']]
        totals['graded_total'] += value
        totals[f'{field["level"]}_total'] += value
        if key in exclusive:
            removed_totals[exclusive[key]] += value
    for f in strict:
        level = 'E2' if any(a['level'] == 'E2' for a in f) else 'E1'
        totals['facts'] += 1
        totals[f'{level}_facts'] += 1
        totals['strict_slots'] += sum(2 if a['core'] else 1 for a in f)

    by_config = []
    for config in configs:
        counts = stats[config]
        counts.update(totals)
        strict_ids = strict_coverage[config]
        removed_hit = Counter()
        for key, grade in coverage[config].items():
            field = fields[key]
            value = POINTS[field['level']] * grade / 4
            counts['graded_hit'] += value
            counts[f'{field["level"]}_hit'] += value
            if key in exclusive:
                removed_hit[exclusive[key]] += value
        for fact in strict:
            hit = {a['id'] for a in fact} <= strict_ids
            level = 'E2' if any(a['level'] == 'E2' for a in fact) else 'E1'
            counts['full_hit'] += hit
            counts[f'{level}_full_hit'] += hit
            counts['core_hit'] += {a['id'] for a in fact if a['core']} <= strict_ids
            counts['strict_slots_hit'] += sum(2 if a['core'] else 1 for a in fact if a['id'] in strict_ids)
        by_config.append({'configuration': config, 'dialogue_id': did, 'counts': counts,
                          'removed_total': removed_totals, 'removed_hit': removed_hit})

    references = [dict(f, id=full_id(did, f['id']), fields=[dict(a, id=full_id(did, a['id'])) for a in f['fields']])
                  for f in references]
    return {'dialogue_id': did, 'facts': references}, predictions, by_config


def export_lines(handle, rows):
    for row in rows:
        handle.write(json.dumps(row, ensure_ascii=False, separators=(',', ':'), allow_nan=False) + '\n')


def export_csv(path, rows):
    with path.open('w', newline='', encoding='utf-8-sig') as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def bootstrap(configs, dialogue_rows):
    import numpy as np

    dids = sorted({row['dialogue_id'] for row in dialogue_rows})
    indices = {did: pos for pos, did in enumerate(dids)}
    keys = [key for pair in HEADLINE.values() for key in pair]
    matrix = {config: np.zeros((len(dids), len(keys))) for config in configs}
    for row in dialogue_rows:
        matrix[row['configuration']][indices[row['dialogue_id']]] = [row['counts'][key] for key in keys]
    rng = random.Random(SEED)
    weights = np.zeros((REPLICATES, len(dids)))
    for i in range(REPLICATES):
        for j in rng.choices(range(len(dids)), k=len(dids)):
            weights[i, j] += 1
    products = {config: weights @ matrix[config] for config in configs}
    distributions = {config: np.divide(values[:, ::2], values[:, 1::2],
                      out=np.full_like(values[:, ::2], np.nan), where=values[:, 1::2] != 0)
                     for config, values in products.items()}

    def limits(distribution):
        finite = distribution[np.isfinite(distribution)]
        return [round(float(x), 12) for x in np.quantile(finite, [.025, .975])] if len(finite) else [None, None]

    interval = {config: {key: limits(values[:, i]) for i, key in enumerate(HEADLINE)}
                for config, values in distributions.items()}
    paired = []
    for left, right in combinations(configs, 2):
        diff = distributions[left] - distributions[right]
        for i, key in enumerate(HEADLINE):
            lower, upper = limits(diff[:, i])
            paired.append({'left': left, 'right': right, 'metric': key, '95_low': lower, '95_high': upper})
    return interval, paired


def summarize(configs, dialogue_rows, directory):
    rows_by_config = defaultdict(list)
    for row in dialogue_rows:
        rows_by_config[row['configuration']].append(row)
    intervals, paired = bootstrap(configs, dialogue_rows)
    families = sorted({cfg['family'] for cfg in configs.values()})
    main, compatible, sensitivity, per_dialogue = [], [], [], []
    extra = {'citation_sufficiency_rate': ('citation_sufficient', 'raw')}
    extra.update({f'{level}_weighted_recall': (f'{level}_hit', f'{level}_total') for level in LEVELS})
    count_keys = sorted({k for r in dialogue_rows for k in r['counts']})
    for config, meta in configs.items():
        rows = rows_by_config[config]
        total, removed_total, removed_hit = Counter(), Counter(), Counter()
        for row in rows:
            total.update(row['counts'])
            removed_total.update(row['removed_total'])
            removed_hit.update(row['removed_hit'])
            per_dialogue.append({'configuration': config, 'dialogue_id': row['dialogue_id'],
                                 **{k: row['counts'][k] for k in count_keys}})
        base = {'algorithm': meta['algorithm'], 'configuration': config, 'family': meta['family'],
                'dialogues': len(rows), 'raw_predictions': total['raw']}
        scores = {key: ratio(total[num], total[den]) for key, (num, den) in (HEADLINE | extra).items()}
        main.append(dict(base, **scores, **{f'{key}_95_{side}': intervals[config][key][i]
                         for key in HEADLINE for i, side in enumerate(('low', 'high'))},
                         **{f'penalty_{i}_count': total[f'penalty_{i}'] for i in range(1, 6)}))
        compatible.append(dict(base, **{key: ratio(total[num], total[den]) for key, (num, den) in AGNAMES.items()},
                               strict_facts=total['facts'], E1_facts=total['E1_facts'], E2_facts=total['E2_facts'],
                               strict_slot_denominator=total['strict_slots']))
        for family in families:
            recall = ratio(total['graded_hit'] - removed_hit[family], total['graded_total'] - removed_total[family])
            sensitivity.append(dict(base, excluded_family=family, removed_reference_weight=removed_total[family],
                                    weighted_atomic_recall=recall,
                                    change_from_full_pool=recall - scores['weighted_atomic_recall'] if recall is not None else None))
    export_csv(directory / 'configuration_metrics.csv', main)
    export_csv(directory / 'agd_compatibility.csv', compatible)
    export_csv(directory / 'family_sensitivity.csv', sensitivity)
    export_csv(directory / 'dialogue_counts.csv', per_dialogue)
    export_csv(directory / 'paired_bootstrap.csv', paired)
    save(directory / 'metrics.json', {'bootstrap_seed': SEED, 'bootstrap_replicates': REPLICATES,
                                      'configuration_metrics': main, 'agd_compatibility': compatible})


def build(directory, work, manifest):
    ids = set()
    dialogue_rows = []
    reference_levels = Counter()
    configs = manifest['configs']
    with (directory / 'reference_pool.jsonl').open('w', encoding='utf-8') as pool, \
            (directory / 'prediction_backfill.jsonl').open('w', encoding='utf-8') as backfill:
        for did in sorted(manifest['packets']):
            packet, review = playback(work, manifest, did)
            ref, predictions, summary = score_dialogue(packet, review, configs)
            for row in predictions:
                verify(row['id'] not in ids, f'duplicate original prediction ID: {row["id"]}')
                ids.add(row['id'])
            export_lines(pool, [ref])
            export_lines(backfill, predictions)
            dialogue_rows.extend(summary)
            reference_levels.update(f['level'] for fact in ref['facts'] for f in fact['fields'])
    verify(len(ids) == manifest['inventory']['predictions'], 'prediction conservation failed')
    verify(len(dialogue_rows) == manifest['inventory']['cells'], 'configuration-dialogue conservation failed')
    summarize(configs, dialogue_rows, directory)
    return dict(manifest['inventory'], reference_levels=dict(reference_levels),
                hashes={p.name: filehash(p) for p in sorted(directory.iterdir())})


def deliver(work, manifest, verify_only=False):
    missing = [did for did in manifest['packets'] if not (work / 'adjudication' / did / 'complete.json').is_file()]
    if missing:
        raise SystemExit(f'{len(missing)} of {len(manifest["packets"])} dialogues lack completed adjudications. No metrics published.')
    verify(source_hashes() == manifest['sources'], 'sources changed since freezing the reference-pool input')
    pilot = read(work / 'pilot_report.json')
    verify(verified_pilot_report(work, manifest, pilot) == pilot, 'accepted pilot report differs from offline replay')
    with tempfile.TemporaryDirectory(prefix='score-', dir=work) as staging:
        directory = Path(staging)
        delivery = build(directory, work, manifest)
        delivery['pilot_dialogues'] = sorted(pilot)
        verify(source_hashes() == manifest['sources'], 'sources changed during offline scoring')
        output = work / 'delivery'
        target = output / 'delivery_manifest.json'
        if verify_only or target.exists():
            verify(read(target) == delivery, 'delivery manifest does not match clean offline recomputation')
            for name, checksum in delivery['hashes'].items():
                verify(filehash(output / name) == checksum, f'published output changed: {name}')
        else:
            output.mkdir(parents=True, exist_ok=True)
            for path in directory.iterdir():
                path.replace(output / path.name)
            freeze(target, delivery)
    print(json.dumps(delivery, ensure_ascii=False, sort_keys=True))
