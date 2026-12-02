"""Freeze the authorized export set and build blind dialogue packets."""

import json
import re
import unicodedata
from collections import Counter, defaultdict
from itertools import combinations
from pathlib import Path

from isc113.common import BASE, digest, filehash, freeze, read, save, validate_input, visible

WORK = BASE / 'runs' / 'reference_pool_v3'
EXPECTED = {'algorithms': 43, 'configurations': 50, 'dialogues': 298, 'cells': 14900,
            'predictions': 72201, 'texts': 19346, 'variants': 20067}
CONVERSATIONS = 'data/dailydialog.jsonl'
A_INPUT = 'inputs/dailydialog.json'
OLD_REFERENCE = 'references/dailydialog_human_adjudicated_588.json'
RUNS = '''cover_v1 efcr_append_v1 efcr_append_v2 efcr_v3_validation elara_append_v1
elara_v1_1 elara_v1_2 elara_v1_3_final elara_v1_temp11_replay elara_v1_temp12_replay
elara_v1_temp13_replay elara_v1_temp14_paired_recovered elara_v1_temp15_paired_recovered
elara_v1_temp16_paired_recovered elara_v1_temp1_replay elara_v1_temp2_paired
elara_v1_temp3_paired_recovered elara_v1_temp3_semantic elara_v1_temp4_paired
elara_v1_temp5_paired elara_v2_append elara_v3_append evidence_adaptive_v1_append
evidence_adaptive_v2_corrected evidence_adaptive_v3_append evidence_adaptive_v4_append
evidence_adaptive_v5_append grace_v1_append main prism_enhanced_v11'''.split()
EXPORTS = tuple(f'runs/{run}/exports/dailydialog.json' for run in RUNS) + tuple(
    f'runs/elara_v1_ablation/exports/{arm}.json' for arm in
    ('no_audit', 'no_explicit', 'no_gap_scan', 'no_implicit', 'supported_only')
) + ('agd_append_1sc_20261123/work/exports/dailydialog.json',
     'results/efcr_v2_research/agreement_or_090/predictions.json',
     'results/efcr_v2_research/source_aware/predictions.json')
PILOT_SIZE = 12


def normalized(text):
    text = ' '.join(unicodedata.normalize('NFC', text).split())
    if text.endswith(('.', '。')) and not text.endswith(('..', '。。')):
        return text[:-1].rstrip()
    return text


def identify(prefix, obj):
    return prefix + digest(obj)[:20]


def unique_by_id(rows):
    index = {row['id']: row for row in rows}
    if len(index) != len(rows):
        raise ValueError('duplicate IDs')
    return index


def algorithm(config):
    return 'efcr_v3' if config.startswith('efcr_g') else config


def family(config):
    if config.startswith('elara_'):
        return 'ELARA'
    if config.startswith(('efcr_', 'evidence_counterfactual_repair')):
        return 'EFCR'
    if config.startswith('evidence_adaptive_'):
        return 'Evidence-Adaptive'
    if config in {'direct_thinking', 'direct_multisample_verifier', 'route1_only',
                  'route2_only', 'dual_without_verifier', 'dual_with_verifier'}:
        return 'Original baselines'
    return config


def source_hashes():
    return {path: filehash(BASE / path) for path in (A_INPUT, CONVERSATIONS, OLD_REFERENCE, *EXPORTS)}


def locate(turns, entry):
    """Resolve exact spans, retaining failures in the submitted citation."""
    turn_id = entry.get('turn_id')
    quote = entry.get('quote')
    if type(turn_id) is not int or turn_id not in turns:
        return {'status': 'wrong_turn'}
    if not isinstance(quote, str) or not quote.strip():
        return {'status': 'empty_quote'}
    text = turns[turn_id]
    if 'start' in entry or 'end' in entry:
        start, end = entry.get('start'), entry.get('end')
        if type(start) is not int or type(end) is not int or not 0 <= start < end <= len(text):
            return {'status': 'invalid_offsets'}
        if text[start:end] != quote:
            return {'status': 'offset_quote_mismatch'}
        hits = [start]
    else:
        hits = [match.start() for match in re.finditer(f'(?={re.escape(quote)})', text)]
        if not hits:
            return {'status': 'quote_not_in_turn'}
    return {'status': 'exact', 'turn_id': turn_id, 'quote': quote,
            'offsets': [[start, start + len(quote)] for start in hits]}


def similarity_pairs(candidates):
    """Suggest four close neighbors using token and character trigrams."""
    features = {}
    for item in candidates:
        text = item['text'].casefold()
        tokens = set(re.findall(r"\w+|[^\w\s]", text))
        chars = {text[i:i + 3] for i in range(len(text) - 2)}
        features[item['id']] = tokens, chars
    neighbors = defaultdict(list)
    for left, right in combinations(features, 2):
        lt, lc = features[left]
        rt, rc = features[right]
        score = (len(lt & rt) / max(1, len(lt | rt)) + len(lc & rc) / max(1, len(lc | rc))) / 2
        if score >= .38:
            neighbors[left].append((-score, right))
            neighbors[right].append((-score, left))
    return sorted({tuple(sorted((left, right))) for left, hits in neighbors.items()
                   for _, right in sorted(hits)[:4]})


def choose_pilot(packets):
    counts = lambda p: len(p['a']['candidates'])
    by_size = sorted(packets, key=lambda p: (counts(p), p['id']))
    size_examples = [by_size[min(len(by_size) - 1, int(q * len(by_size)))] for q in (.15, .50, .85, 1)]
    offset = lambda p: sum('start' in e or 'end' in e for c in p['a']['citations'] for e in c['submitted'])
    ambiguous = lambda p: sum(1 for c in p['a']['candidates'] if
                              re.search(r'\b(?:may|might|probably|likely|could|possibly)\b', c['text'], re.I))
    picked = {p['id'] for p in size_examples}
    for key in (offset, ambiguous):
        evidence_examples = sorted((p for p in packets if p['id'] not in picked and key(p)),
                                   key=lambda p: (counts(p), p['id']))
        for q in (.25, .50, .75, 1):
            picked.add(evidence_examples[min(len(evidence_examples) - 1, int(q * len(evidence_examples)))]['id'])
    if len(picked) != PILOT_SIZE:
        raise ValueError('unexpected calibration coverage')
    return sorted(picked)


def prepare(work=WORK):
    checksums = source_hashes()
    sides = {row['dialogue_id']: validate_input(row) for row in read(BASE / A_INPUT)}
    complete = {}
    with (BASE / CONVERSATIONS).open(encoding='utf-8') as handle:
        for line in handle:
            row = json.loads(line)
            if row['id'] in sides:
                if row['id'] in complete or visible(row, 'A_to_B') != sides[row['id']]['visible_turns']:
                    raise ValueError(f'A/B transcript mismatch for {row["id"]}')
                complete[row['id']] = row['turns']
    if set(sides) != set(complete):
        raise ValueError('incomplete full transcripts')

    candidates = {did: {} for did in sides}
    raw = defaultdict(list)
    citation_bundles = defaultdict(dict)
    configs = {}
    cells = Counter()
    batches = Counter()

    def candidate(did, text):
        key = normalized(text)
        if not key:
            raise ValueError(f'empty claim for {did}')
        return candidates[did].setdefault(key, {'id': identify('c', [did, key]), 'text': key,
                                               'certainty': set(), 'seed': False})

    for path in EXPORTS:
        for row in read(BASE / path):
            did, config = row['dialogue_id'], row['method']
            if row['item_id'] != sides[did]['item_id'] or row['direction'] != 'A_to_B':
                raise ValueError(f'prediction identity mismatch in {path} for {did}')
            config_row = {'algorithm': algorithm(config), 'family': family(config), 'export': path}
            if configs.setdefault(config, config_row) != config_row:
                raise ValueError(f'ambiguous export for {config}')
            cells[config, did] += 1
            for index, claim in enumerate(row['claims']):
                text, certainty = claim['claim'], claim['certainty']
                if certainty not in ('asserted', 'qualified'):
                    raise ValueError(f'unknown epistemic status for {did}')
                item = candidate(did, text)
                item['certainty'].add(certainty)
                refs = claim['evidence']
                qid = identify('q', [item['id'], refs])
                bundle = citation_bundles[did].setdefault(qid, {'id': qid, 'candidate_id': item['id'],
                                                                'certainty': set(), 'submitted': refs})
                bundle['certainty'].add(certainty)
                raw[did].append({'id': identify('p', [config, did, index]), 'configuration': config,
                                 'algorithm': config_row['algorithm'], 'family': config_row['family'],
                                 'dialogue_id': did, 'export': path, 'index': index, 'claim': text,
                                 'certainty': certainty, 'candidate_id': item['id'], 'citation_id': qid})
                batches[config_row['algorithm'] if config_row['algorithm'] == 'efcr_v3' or config in
                        ('elara_evidence_graph_v1_2', 'elara_evidence_lattice_v1_temp16') else 'historical_40'] += 1

    counts = {'algorithms': len({c['algorithm'] for c in configs.values()}), 'configurations': len(configs),
              'dialogues': len(sides), 'cells': len(cells), 'predictions': sum(map(len, raw.values())),
              'texts': sum(map(len, candidates.values())), 'variants': sum(len(c['certainty'])
                  for items in candidates.values() for c in items.values())}
    if counts != EXPECTED or set(cells) != {(config, did) for config in configs for did in sides} or set(cells.values()) != {1}:
        raise ValueError(f'input inventory differs from frozen scope: {counts}')
    if dict(batches) != {'historical_40': 60896, 'efcr_v3': 6931, 'elara_evidence_graph_v1_2': 1966,
                         'elara_evidence_lattice_v1_temp16': 2408}:
        raise ValueError(f'prediction batches differ from frozen scope: {batches}')

    seeds = defaultdict(list)
    for row in read(BASE / OLD_REFERENCE):
        did = row['dialogue_id']
        for claim in row['claims']:
            item = candidate(did, claim['claim'])
            item['seed'] = True
            seeds[did].append({'legacy_id': claim['claim_id'], 'candidate_id': item['id']})
    if sum(map(len, seeds.values())) != 588:
        raise ValueError('legacy candidates differ from frozen scope')

    packets = []
    for did in sorted(sides):
        a_turns = sides[did]['visible_turns']
        lookup = {t['turn_id']: t['text'] for t in a_turns}
        text_rows = [dict(id=c['id'], text=c['text'], certainty=sorted(c['certainty']) or ['legacy'])
                     for c in sorted(candidates[did].values(), key=lambda c: c['id'])]
        cite_rows = [dict(c, certainty=sorted(c['certainty']), located=[locate(lookup, e) for e in c['submitted']])
                     for c in sorted(citation_bundles[did].values(), key=lambda c: c['id'])]
        packets.append({'id': did, 'a': {'turns': a_turns, 'candidates': text_rows, 'citations': cite_rows,
                                         'similar_pairs': similarity_pairs(text_rows)},
                        'b': {'turns': [{'turn_id': i, 'speaker': 'A' if i % 2 else 'B', 'text': s}
                                        for i, s in enumerate(complete[did], 1)]},
                        'private': {'raw': sorted(raw[did], key=lambda r: r['id']), 'legacy': seeds[did]}})
    if checksums != source_hashes():
        raise ValueError('source files changed while preparing')
    manifest = {'version': 1, 'inventory': counts, 'prediction_batches': dict(batches), 'sources': checksums,
                'configs': configs, 'pilot': choose_pilot(packets),
                'packets': {p['id']: digest(p) for p in packets}}
    freeze(work / 'manifest.json', manifest)
    for p in packets:
        target = work / 'packets' / (p['id'] + '.json')
        if not target.exists() or digest(read(target)) != digest(p):
            save(target, p)
    return manifest


def load_packet(work, manifest, did):
    packet = read(Path(work) / 'packets' / (did + '.json'))
    if digest(packet) != manifest['packets'][did]:
        raise ValueError(f'frozen packet checksum mismatch for {did}')
    return packet
