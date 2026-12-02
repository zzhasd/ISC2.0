"""Original reference_pool score.py scoring functions, with frozen protocol constants inlined."""
from collections import Counter, defaultdict

POINTS = {'E1':1,'E2':1,'E3':.75}
LEVELS = ('E1','E2','E3')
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


