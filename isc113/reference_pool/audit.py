"""Checkpointed A-only review, full-dialogue pool construction and alignment."""

import json
import re
import time
from collections import defaultdict
from pathlib import Path

from isc113.common import digest, freeze, read, save

from .backend import ReviewConnectionError, ReviewError, ReviewSession, UsageLimitError
from .inputs import load_packet, locate, normalized, unique_by_id
from .rubric import (A_PROMPT, A_SCHEMA, CHECK_A_PROMPT, CHECK_B_PROMPT, CHECK_SCHEMA,
                     LEVELS, MAP_PROMPT, MAP_SCHEMA, POOL_PROMPT, POOL_SCHEMA, PROTOCOL)


def verify(condition, message):
    if not condition:
        raise ValueError(message)


def shape(value, schema, where='output'):
    if 'enum' in schema:
        verify(any(type(value) is type(choice) and value == choice for choice in schema['enum']),
               f'{where} has an unexpected enum value')
        return
    expected = {'array': list, 'object': dict, 'string': str, 'integer': int, 'boolean': bool}[schema['type']]
    verify(type(value) is expected, f'{where} must be {expected.__name__}')
    if expected is dict:
        verify(set(value) == set(schema['properties']), f'{where} has invalid keys')
        for key, child in schema['properties'].items():
            shape(value[key], child, where + '.' + key)
    elif expected is list:
        for i, item in enumerate(value):
            shape(item, schema['items'], f'{where}[{i}]')


def review_spans(turns, spans):
    result = [locate(turns, row) for row in spans]
    verify(all(row['status'] == 'exact' for row in result), f'unlocatable review evidence: {spans}')
    return result


def is_b_fact(text):
    if not re.match(r"^B(?:\s|['’]s\s)", text.strip(), re.I):
        return False
    return not re.match(r'^B\s+(?:(?:has|had)\s+been|was|is|got|gets)\s+(?:just\s+)?asked\s+'
                        r'(?:an?\s+question\b|the\s+question\b|by\s+A\s+(?:whether|if|what|when|where|why|how|about)\b)',
                        text.strip(), re.I)


def a_index(result, candidates, citations, turns):
    shape(result, A_SCHEMA)
    claims = defaultdict(list)
    for atom in result['atoms']:
        verify(atom['candidates'] and len(set(atom['candidates'])) == len(atom['candidates']), 'invalid A atom members')
        for cid in atom['candidates']:
            claims[cid].append({key: value for key, value in atom.items() if key != 'candidates'})
    quotes = grouped_rows(result['citations'])
    verify(set(claims) == {c['id'] for c in candidates}, 'missing or unexpected A candidate IDs')
    verify(set(quotes) == {c['id'] for c in citations}, 'missing or unexpected A citation IDs')
    for cid, atoms in claims.items():
        keys = {normalized(a['text']).casefold() for a in atoms}
        verify(len(keys) == len(atoms) and '' not in keys, f'empty or duplicate A atom: {cid}')
        for atom in atoms:
            verify(bool(atom['evidence']) == (atom['level'] in LEVELS), f'A tier/evidence mismatch: {cid}')
            if atom['level'] in LEVELS:
                verify(is_b_fact(atom['text']), f'positive atom must describe a substantive B fact: {cid}')
            review_spans(turns, atom['evidence'])
            verify(bool(atom['reason'].strip()), f'missing A reason: {cid}')
    for row in quotes.values():
        verify(bool(row['reason'].strip()), f'missing citation reason: {row["id"]}')
    return {cid: {'id': cid, 'atoms': atoms} for cid, atoms in claims.items()}, quotes


def grouped_rows(rows):
    expanded = []
    for group in rows:
        verify(bool(group['ids']), 'empty adjudication group')
        data = {key: value for key, value in group.items() if key != 'ids'}
        expanded.extend(dict(data, id=key) for key in group['ids'])
    return unique_by_id(expanded)


def pool_index(result, atoms, full):
    shape(result, POOL_SCHEMA)
    facts = unique_by_id(result['facts'])
    fields = unique_by_id([field for fact in facts.values() for field in fact['fields']])
    keys = {normalized(f['text']).casefold() for f in fields.values()}
    verify(len(keys) == len(fields) and '' not in keys, 'duplicate or empty reference field texts')
    for fact in facts.values():
        verify(re.fullmatch(r'f[1-9]\d*', fact['id']), f'invalid reference fact ID: {fact["id"]}')
        verify(is_b_fact(fact['text']) and any(f['core'] for f in fact['fields']), f'invalid reference fact: {fact["id"]}')
        for field in fact['fields']:
            verify(re.fullmatch(re.escape(fact['id']) + r'\.[1-9]\d*', field['id']),
                   f'invalid or misparented reference field ID: {field["id"]}')
            verify(is_b_fact(field['text']), f'reference field must describe a substantive B fact: {field["id"]}')
            source = atoms.get(field['source'])
            verify(source and source['level'] in LEVELS and field['reason'].strip(),
                   f'missing or unsupported reference source: {field["id"]}')
            verify(bool(field['corroboration']) == (field['status'] == 'confirmed'),
                   f'corroboration/status mismatch: {field["id"]}')
            review_spans(full, field['corroboration'])
            if source['level'] == 'E3' and field['status'] == 'unresolved':
                verify(re.search(r'\b(may|might|could|possibly|probably|perhaps|possible|likely|potentially|'
                                 r'seems?|appears?|suggests?)\b|可能|或许|似乎', field['text'], re.I),
                       f'unresolved E3 requires explicit qualification: {field["id"]}')
    return facts, fields


def map_index(result, requested, fields, full):
    shape(result, MAP_SCHEMA)
    mapped = grouped_rows(result['atoms'])
    verify(set(mapped) == set(requested), 'missing or unexpected mapped atom IDs')
    for key, row in mapped.items():
        if row['match']:
            verify(row['target'] in fields and requested[key]['level'] in LEVELS and row['status'] in ('confirmed', 'unresolved'),
                   f'invalid positive mapping: {key}')
        else:
            verify(not row['target'], f'zero mapping has target: {key}')
        verify(bool(row['contradiction']) == (row['status'] == 'refuted'), f'invalid contradiction/status: {key}')
        verify(bool(row['evidence']) == (row['status'] in ('confirmed', 'refuted')), f'invalid status/evidence: {key}')
        review_spans(full, row['evidence'])
        verify(row['reason'].strip(), f'missing final reason: {key}')
    return mapped


def stage(directory, name, prompt, payload, schema, validate, reviewer):
    directory = Path(directory)
    path = directory / (name + '.json')
    binding = digest([PROTOCOL, name, prompt, payload, schema])
    prototype = directory.parent / 'primary' / path.name
    if not path.exists() and directory.name == 'reconciled' and prototype.exists():
        candidate = read(prototype)
        if candidate['binding'] == binding:
            path = prototype
    if path.exists():
        checkpoint = read(path)
        verify(checkpoint['binding'] == binding, f'checkpoint binding mismatch: {path}')
        verify(checkpoint['output_hash'] == digest(checkpoint['output']), f'checkpoint output checksum mismatch: {path}')
        return validate(checkpoint['output'])
    if reviewer is None:
        raise FileNotFoundError(path)

    directory.mkdir(parents=True, exist_ok=True)
    correction = ''
    for attempt in range(1, 4):
        record = {'stage': name, 'binding': binding, 'attempt': attempt}
        try:
            output, trace = reviewer.judge(prompt + correction, payload, schema)
            record.update(trace, output_hash=digest(output))
            result = validate(output)
        except ValueError as exc:
            correction = ('\nThe previous output failed validation. Recheck scope, IDs and exact quote spelling. '
                          + str(exc)[:280])
            record['error'] = str(exc)
            save(directory / f'{name}.invalid.{attempt}.json', {'record': record, 'output': output})
        except ReviewError as exc:
            record['error'] = str(exc)
            raise
        else:
            save(path, {'binding': binding, 'output_hash': digest(output), 'trace': trace, 'output': output})
            return result
        finally:
            with (directory / 'attempts.jsonl').open('a', encoding='utf-8') as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + '\n')
    raise ReviewError(f'exhausted validation retries for {directory.name}/{name}: {correction}')


def chunks(rows, max_size):
    return (rows[start:start + max_size] for start in range(0, len(rows), max_size))


def aliases(packet):
    original_claims = packet['a']['candidates']
    original_cites = packet['a']['citations']
    candidate_ids = {c['id']: 'c' + str(i) for i, c in enumerate(original_claims, 1)}
    cite_ids = {c['id']: 'q' + str(i) for i, c in enumerate(original_cites, 1)}
    candidates = [{'id': candidate_ids[c['id']], 'text': c['text']} for c in original_claims]
    citations = [dict(id=cite_ids[c['id']], candidate_id=candidate_ids[c['candidate_id']],
                      located=c['located']) for c in original_cites]
    for c in citations:
        c['quotes'] = [{'turn_id': span['turn_id'], 'quote': span['quote']}
                       for span in c['located'] if span['status'] == 'exact']
    return candidate_ids, cite_ids, candidates, citations


def candidate_batches(candidates, similarity, size=52):
    """Keep suggested paraphrases nearby without treating edges as equivalence."""
    neighbors = defaultdict(set)
    for left, right in similarity:
        neighbors[left].add(right)
        neighbors[right].add(left)
    remaining = unique_by_id(candidates)
    batch = []
    suggested = set()
    while remaining:
        options = suggested & remaining.keys() or remaining.keys()
        key = min(options, key=lambda cid: (-len(neighbors[cid] & remaining.keys()), cid))
        batch.append(remaining.pop(key))
        suggested.update(neighbors[key])
        if len(batch) == size:
            yield batch
            batch, suggested = [], set()
    if batch:
        yield batch


def assemble(packet, directory, reviewer=None, issues=None):
    candidate_ids, cite_ids, candidates, citations = aliases(packet)
    a_turns, b_turns = packet['a']['turns'], packet['b']['turns']
    a_lookup = {r['turn_id']: r['text'] for r in a_turns}
    full_lookup = {r['turn_id']: r['text'] for r in b_turns}
    a_feedback = issues['a'] if issues else []
    b_feedback = issues['b'] if issues else []
    claims, reviewed_quotes = {}, {}
    citations_by_claim = defaultdict(list)
    for c in citations:
        if c['quotes']:
            citations_by_claim[c['candidate_id']].append(c)
    similarity = [(candidate_ids[a], candidate_ids[b]) for a, b in packet['a']['similar_pairs']]
    claim_info = unique_by_id(candidates)
    for n, batch in enumerate(candidate_batches(candidates, similarity)):
        batch_ids = {r['id'] for r in batch}
        citations_for_batch = [dict(id=c['id'], candidate_id=c['candidate_id'], quotes=c['quotes'])
                               for cid in sorted(batch_ids) for c in citations_by_claim[cid]]
        payload = {'visible_A': a_turns, 'candidates': batch, 'citation_bundles': citations_for_batch,
                   'similar_pairs': [[a, b] for a, b in similarity if a in batch_ids and b in batch_ids],
                   'disputed_A_judgments_to_recheck': [r for r in a_feedback if r['id'] in
                       batch_ids | {c['id'] for c in citations_for_batch}]}
        a, q = stage(directory, f'A{n:02}', A_PROMPT, payload, A_SCHEMA,
                     lambda output: a_index(output, batch, citations_for_batch, a_lookup), reviewer)
        claims.update(a)
        reviewed_quotes.update(q)

    verified_citations = {}
    for c in citations:
        semantic = reviewed_quotes.get(c['id'])
        support = semantic['support'] if semantic else 'none'
        structural = 'missing' if not c['located'] else (
            'valid' if all(s['status'] == 'exact' for s in c['located']) else 'invalid')
        effective = 'partial' if support == 'sufficient' and structural == 'invalid' else support
        verified_citations[c['id']] = {'support': effective, 'valid_spans_support': support,
                                       'structure': structural, 'reason': semantic['reason'] if semantic else
                                       'No quoted span is bound to an original A turn.', 'located': c['located']}

    atoms = {}
    key_by_atom = {}
    claim_atoms = {}
    for candidate in candidates:
        cid = candidate['id']
        members = []
        for atom in claims[cid]['atoms']:
            key = (normalized(atom['text']), atom['level'], atom['hedged'])
            aid = key_by_atom.get(key)
            if aid is None:
                aid = key_by_atom[key] = 'a' + str(len(atoms) + 1)
                atoms[aid] = dict(atom, id=aid, from_candidates=[cid])
            else:
                shared = atoms[aid]
                shared['from_candidates'].append(cid)
                if len(atom['evidence']) < len(shared['evidence']):
                    shared.update(evidence=atom['evidence'], reason=atom['reason'])
            members.append(aid)
        claim_atoms[cid] = members

    facts, annotated_fields, decisions = finish_pool(directory, reviewer, b_turns, full_lookup, atoms,
                                                      similarity, b_feedback, claim_info)
    return {'id': packet['id'], 'candidate_ids': candidate_ids, 'cite_ids': cite_ids, 'claims': claims,
            'claim_atoms': claim_atoms, 'citations': verified_citations, 'atoms': atoms, 'decisions': decisions,
            'facts': [dict(f, fields=[annotated_fields[field['id']] for field in f['fields']]) for f in facts.values()]}


def finish_pool(directory, reviewer, b_turns, full_lookup, atoms, similarity, b_feedback, claim_info):
    rejected = []
    for revision in range(3):
        suffix = '' if revision == 0 else f'_revision{revision}'
        pool_payload = {'complete_true_dialogue': b_turns, 'locked_A_atoms': list(atoms.values()),
                        'similar_candidate_pairs': similarity, 'disputed_full_dialogue_judgments_to_recheck': b_feedback,
                        'inconsistent_fields_to_correct_or_remove': rejected}
        facts, fields = stage(directory, 'pool' + suffix, POOL_PROMPT, pool_payload, POOL_SCHEMA,
                              lambda output: pool_index(output, atoms, full_lookup), reviewer)
        annotated_fields = {key: dict(field, level=atoms[field['source']]['level'],
                                       a_evidence=atoms[field['source']]['evidence']) for key, field in fields.items()}
        decisions = {}
        for n, batch in enumerate(chunks(list(atoms.values()), 70)):
            batch_index = unique_by_id(batch)
            payload = {'complete_true_dialogue': b_turns, 'fixed_pool_fields': list(annotated_fields.values()),
                       'requested_atoms': batch, 'original_wording': {cid: claim_info[cid]['text'] for atom in batch
                           for cid in atom['from_candidates']}, 'disputed_mappings_to_recheck':
                       feedback_for_batch(b_feedback, batch)}
            decisions.update(stage(directory, f'M{n:02}' + suffix, MAP_PROMPT, payload, MAP_SCHEMA,
                                   lambda output: map_index(output, batch_index, fields, full_lookup), reviewer))
        rejected = [{'field': field, 'refutation': decisions[field['source']]} for field in annotated_fields.values()
                    if decisions[field['source']]['status'] == 'refuted']
        if not rejected:
            return facts, annotated_fields, decisions
    raise ReviewError('pool and mapping disagree on explicitly refuted source atoms')


def feedback_for_batch(issues, batch):
    selected = []
    for issue in issues:
        origin = set(issue['original_candidate_ids'])
        affected = [atom['id'] for atom in batch if origin.intersection(atom['from_candidates'])]
        if affected:
            selected.append(dict(issue, related_current_atoms=affected))
    return selected


def scope_full_feedback(issues, atoms, fields):
    """Bind calibration notes to original candidate IDs before atom IDs can change."""
    scoped = []
    for row in issues:
        key = row['id']
        reviewed = atoms[key] if key in atoms else fields[key]
        origin = atoms[reviewed['source']] if key in fields else reviewed
        scoped.append({'previous_object_id': key, 'previous_text': reviewed['text'],
                       'original_candidate_ids': origin['from_candidates'], 'reason': row['reason']})
    return scoped


def calibration(packet, result, directory, reviewer):
    a_turns = packet['a']['turns']
    _, _, candidates, citations = aliases(packet)
    fields = {f['id']: f for fact in result['facts'] for f in fact['fields']}
    atoms, decisions = result['atoms'], result['decisions']
    strata = defaultdict(list)
    for key, atom in atoms.items():
        row = decisions[key]
        risk = 'refuted' if row['contradiction'] else 'partial' if 0 < row['match'] < 4 else atom['level']
        strata[risk].append(key)
    keys = sorted({key for stratum in strata.values() for key in stratum[:3]})
    candidate_keys = {cid for key in keys for cid in atoms[key]['from_candidates'][:1]}
    quote_strata = defaultdict(list)
    for c in citations:
        if c['quotes']:
            quote_strata[result['citations'][c['id']]['support']].append(c)
    sampled_quotes = [c for group in quote_strata.values() for c in group[:2]]
    candidate_text = {row['id']: row['text'] for row in candidates}
    a_payload = {'visible_A': a_turns, 'examples': [dict(c, previous=result['claims'][c['id']]['atoms'])
                       for c in candidates if c['id'] in candidate_keys],
                 'citations': [dict(c, claim_text=candidate_text[c['candidate_id']], previous=result['citations'][c['id']])
                               for c in sampled_quotes]}
    b_payload = {'complete_true_dialogue': packet['b']['turns'], 'pool': list(fields.values()),
                 'examples': [dict(atoms[key], previous=decisions[key]) for key in keys]}

    def validated(output, allowed):
        shape(output, CHECK_SCHEMA)
        rows = unique_by_id(output['issues'])
        verify(rows.keys() <= allowed and all(r['reason'].strip() for r in rows.values()), 'invalid calibration issue')
        return [rows[key] for key in sorted(rows)]

    issue_a = stage(directory, 'check_A', CHECK_A_PROMPT, a_payload, CHECK_SCHEMA,
                    lambda output: validated(output, candidate_keys | {r['id'] for r in sampled_quotes}), reviewer)
    issue_b = stage(directory, 'check_B', CHECK_B_PROMPT, b_payload, CHECK_SCHEMA,
                    lambda output: validated(output, set(keys) | set(fields)), reviewer)
    return {'a': issue_a, 'b': scope_full_feedback(issue_b, atoms, fields)}


def review_missing(action, command):
    try:
        return action(None)
    except FileNotFoundError:
        with ReviewSession(command) as reviewer:
            return action(reviewer)


def judge_dialogue(work, manifest, did, command, pilot):
    packet = load_packet(work, manifest, did)
    root = work / 'adjudication' / did
    target = root / 'complete.json'
    if target.exists():
        return read(target)
    calibration_root = root / 'calibration'
    finish_started_review = did in manifest['pilot'] and any(
        (calibration_root / name).is_file() for name in ('check_A.json', 'check_B.json'))
    connection_failures = 0
    other_failures = 0
    while True:
        try:
            result = review_missing(lambda reviewer: assemble(packet, root / 'primary', reviewer), command)
            issues = None
            if pilot or finish_started_review:
                issues = review_missing(lambda reviewer: calibration(packet, result, calibration_root, reviewer), command)
                if issues['a'] or issues['b']:
                    result = review_missing(lambda reviewer: assemble(packet, root / 'reconciled', reviewer, issues), command)
            record = {'binding': digest([PROTOCOL, manifest['packets'][did]]), 'pilot_issues': issues,
                      'result_hash': digest(result), 'result': result}
            freeze(target, record)
            return record
        except UsageLimitError:
            raise
        except ReviewConnectionError:
            connection_failures += 1
            if connection_failures > 2:
                raise
            time.sleep(15 * connection_failures)
        except ReviewError:
            other_failures += 1
            if other_failures > 1:
                raise


def playback(work, manifest, did):
    packet = load_packet(work, manifest, did)
    root = work / 'adjudication' / did
    row = read(root / 'complete.json')
    verify(row['binding'] == digest([PROTOCOL, manifest['packets'][did]]), f'invalid final binding: {did}')
    baseline = assemble(packet, root / 'primary')
    if row['pilot_issues'] is not None:
        verify(did in manifest['pilot'], f'unexpected calibration record: {did}')
        issues = calibration(packet, baseline, root / 'calibration', None)
        verify(issues == row['pilot_issues'], f'changed calibration result: {did}')
        if issues['a'] or issues['b']:
            baseline = assemble(packet, root / 'reconciled', issues=issues)
    verify(digest(baseline) == row['result_hash'] and baseline == row['result'], f'invalid final adjudication: {did}')
    return packet, baseline


def verified_pilot_report(work, manifest, ids):
    ids = tuple(ids)
    verify(ids and len(set(ids)) == len(ids) and set(ids) <= set(manifest['pilot']),
           'pilot IDs must be unique members of the frozen calibration shortlist')
    report = {}
    for did in ids:
        row = read(work / 'adjudication' / did / 'complete.json')
        verify(row['pilot_issues'] is not None, f'independent calibration has not finished: {did}')
        playback(work, manifest, did)
        report[did] = {'issues': row['pilot_issues'], 'result_hash': row['result_hash']}
    return report
