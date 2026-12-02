"""Regression checks for reference admission, evidence, and score conservation."""

import csv
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from isc113.common import digest, read, save

from .audit import (a_index, assemble, feedback_for_batch, map_index, playback, pool_index,
                    scope_full_feedback, verified_pilot_report)
from .__main__ import run_batch
from .backend import ReviewConnectionError, ReviewError, UsageLimitError, next_quota_retry, turn_error
from .inputs import locate, normalized
from .rubric import PROTOCOL
from .score import bootstrap, build, grade_prediction, score_dialogue


class ScriptedReviewer:
    def __init__(self):
        self.calls = []

    def judge(self, prompt, payload, schema):
        if 'visible_A' in payload:
            self.calls.append('A')
            assert 'complete_true_dialogue' not in payload
            assert all(set(c) == {'id', 'text'} for c in payload['candidates'])
            result = {'atoms': [
                {'candidates': ['c1'], 'text': 'B leaves in June', 'level': 'E3', 'hedged': False,
                 'evidence': [{'turn_id': 1, 'quote': 'June may work for you'}], 'reason': 'June is proposed.'},
                {'candidates': ['c2'], 'text': 'B already left', 'level': 'unsupported', 'hedged': False,
                 'evidence': [], 'reason': 'The date discussed is in the future.'},
            ], 'citations': [{'ids': ['q1'], 'support': 'sufficient', 'reason': 'Specific proposed timing.'}]}
        elif 'fixed_pool_fields' not in payload:
            self.calls.append('pool')
            assert len(payload['complete_true_dialogue']) == 2
            result = {'facts': [{'id': 'f1', 'text': 'B may leave in June', 'fields': [
                {'id': 'f1.1', 'text': 'B may leave in June', 'source': 'a1', 'core': True,
                 'status': 'unresolved', 'corroboration': [], 'reason': 'Possible only.'}]}]}
        else:
            self.calls.append('map')
            result = {'atoms': [
                {'ids': ['a1'], 'status': 'unresolved', 'target': 'f1.1', 'match': 4, 'contradiction': 0,
                 'evidence': [], 'reason': 'Same content.'},
                {'ids': ['a2'], 'status': 'refuted', 'target': '', 'match': 0, 'contradiction': 3,
                 'evidence': [{'turn_id': 2, 'quote': 'I have not left'}], 'reason': 'Event status is explicitly denied.'},
            ]}
        return result, {'thread_id': 'fixture', 'turn_id': str(len(self.calls)), 'usage': None}


def fixture():
    a1 = {'turn_id': 1, 'text': 'June may work for you if you want to leave.'}
    b1 = {'turn_id': 2, 'speaker': 'B', 'text': 'I have not left, and the date is undecided.'}
    ref = {'turn_id': 1, 'quote': 'June may work for you'}

    def raw(i, config, candidate_id, citation_id, certainty):
        return {'id': f'p{i}', 'configuration': config, 'family': config, 'dialogue_id': 'test_1',
                'candidate_id': candidate_id, 'citation_id': citation_id, 'certainty': certainty}

    return {'id': 'test_1', 'a': {'turns': [a1], 'candidates': [
        {'id': 'text1', 'text': 'B leaves in June', 'certainty': ['asserted', 'qualified']},
        {'id': 'text2', 'text': 'B already left', 'certainty': ['asserted']},
    ], 'citations': [
        {'id': 'cite1', 'candidate_id': 'text1', 'certainty': ['asserted', 'qualified'],
         'located': [locate({1: a1['text']}, ref)], 'submitted': [ref]},
        {'id': 'cite2', 'candidate_id': 'text2', 'certainty': ['asserted'],
         'located': [{'status': 'wrong_turn'}], 'submitted': [{'turn_id': 2, 'quote': 'I have not left'}]},
    ], 'similar_pairs': []}, 'b': {'turns': [dict(a1, speaker='A'), b1]}, 'private': {'legacy': [], 'raw': [
        raw(1, 'first', 'text1', 'cite1', 'qualified'),
        raw(2, 'first', 'text1', 'cite1', 'asserted'),
        raw(3, 'first', 'text2', 'cite2', 'asserted'),
    ]}}


class ReferencePoolTests(unittest.TestCase):
    def test_connection_failures_are_distinct_from_quota_and_adjudication_errors(self):
        for message in ('idle timeout waiting for SSE', 'workspace routing discovery failed'):
            error = {'id': 'example', 'error': {'message': message, 'codexErrorInfo': 'other'}}
            self.assertIsInstance(turn_error(error), ReviewConnectionError)
        error = {'id': 'example', 'error': {'message': 'schema rejected', 'codexErrorInfo': 'other'}}
        self.assertIs(type(turn_error(error)), ReviewError)

    def test_batch_retries_only_transport_failures_and_clears_recovered_status(self):
        with tempfile.TemporaryDirectory() as folder:
            work = Path(folder)
            args = SimpleNamespace(workers=1, codex='codex')
            status_path = work / 'production_status.json'
            save(status_path, {'failures': {'delayed': 'prior error'}})
            with patch('isc113.reference_pool.__main__.judge_dialogue',
                       side_effect=[ReviewConnectionError('network error'), None, None]) as judge, \
                    patch('isc113.reference_pool.__main__.time.sleep'):
                run_batch(work, {}, ['ordinary', 'delayed'], args, pilot=False)
            self.assertEqual([call.args[2] for call in judge.call_args_list], ['delayed', 'ordinary', 'delayed'])
            self.assertEqual(read(status_path), {'expected': 2, 'completed': ['delayed', 'ordinary'], 'failures': {}})

    def test_quota_error_waits_for_every_exhausted_window(self):
        turn = {'id': 'example', 'error': {'codexErrorInfo': 'usageLimitExceeded'}}
        self.assertIsInstance(turn_error(turn), UsageLimitError)
        self.assertIsInstance(turn_error({'id': 'example', 'error': None}), ReviewError)
        rate = {'rateLimits': {'primary': {'usedPercent': 100, 'resetsAt': 140},
                               'secondary': {'usedPercent': 100, 'resetsAt': 500}}}
        self.assertEqual(next_quota_retry(rate, 100), 530)
        self.assertEqual(next_quota_retry(rate, 600), 900)

    def test_normalization_keeps_case_and_material_punctuation(self):
        self.assertEqual(normalized(' B   left . '), 'B left')
        self.assertEqual(normalized('B left。'), 'B left')
        self.assertEqual(normalized('B left...'), 'B left...')
        self.assertNotEqual(normalized('B left?'), normalized('B left.'))
        self.assertNotEqual(normalized('B visited US'), normalized('B visited us'))

    def test_exact_occurrences_and_explicit_offsets(self):
        lookup = {1: 'A A'}
        self.assertEqual(locate(lookup, {'turn_id': 1, 'quote': 'A'})['offsets'], [[0, 1], [2, 3]])
        self.assertEqual(locate(lookup, {'turn_id': 2, 'quote': 'A'})['status'], 'wrong_turn')
        self.assertEqual(locate(lookup, {'turn_id': 1, 'quote': 'A', 'start': 1, 'end': 2})['status'],
                         'offset_quote_mismatch')

    def test_reject_positive_unsupported_and_unproven_refutation(self):
        source = {'a1': {'level': 'unsupported'}}
        field = {'id': 'f1.1', 'text': 'B left', 'core': True, 'source': 'a1',
                 'status': 'unresolved', 'corroboration': [], 'reason': 'fixture'}
        with self.assertRaisesRegex(ValueError, 'unsupported reference source'):
            pool_index({'facts': [{'id': 'f1', 'text': 'B left', 'fields': [field]}]}, source, {})
        mapping = {'ids': ['a1'], 'status': 'refuted', 'target': '', 'match': 0, 'contradiction': 3,
                   'evidence': [], 'reason': 'no refutation span'}
        with self.assertRaisesRegex(ValueError, 'status/evidence'):
            map_index({'atoms': [mapping]}, source, {}, {})

    def test_a_question_is_evidence_to_interpret_not_a_b_fact(self):
        quote = {'turn_id': 1, 'quote': 'Can you tell me about it?'}
        candidate = {'id': 'c1', 'text': 'A asked B a question'}
        atom = {'candidates': ['c1'], 'text': candidate['text'], 'level': 'E1', 'hedged': False,
                'evidence': [quote], 'reason': 'A asks the question directly.'}
        with self.assertRaisesRegex(ValueError, 'substantive B fact'):
            a_index({'atoms': [atom], 'citations': []}, [candidate], [], {1: quote['quote']})
        atom.update(text='B was asked a question')
        with self.assertRaisesRegex(ValueError, 'substantive B fact'):
            a_index({'atoms': [atom], 'citations': []}, [candidate], [], {1: quote['quote']})

    def test_calibration_notes_follow_candidates_when_local_atom_ids_change(self):
        original = {'a1': {'text': 'B left', 'from_candidates': ['c1']}}
        notes = scope_full_feedback([{'id': 'a1', 'reason': 'Check past event.'}], original, {})
        new = [{'id': 'a1', 'from_candidates': ['c2']}, {'id': 'a9', 'from_candidates': ['c1']}]
        self.assertEqual(feedback_for_batch(notes, new)[0]['related_current_atoms'], ['a9'])

    def test_full_pipeline_locks_a_and_backfills_every_occurrence(self):
        packet = fixture()
        reviewer = ScriptedReviewer()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            live = assemble(packet, path, reviewer)
            self.assertEqual(assemble(packet, path), live)
        self.assertEqual(reviewer.calls, ['A', 'pool', 'map'])
        self.assertEqual(len(live['facts']), 1)
        pool, rows, stats = score_dialogue(packet, live, {'first': {}, 'empty': {}})
        self.assertEqual([r['points'] for r in rows], [.75, .1875, -3])
        self.assertEqual(rows[2]['atoms'][0]['evidence_sides'], ['B'])
        self.assertEqual(rows[2]['citation']['structure'], 'invalid')
        self.assertEqual(rows[1]['citation']['support'], 'partial')
        self.assertEqual(pool['facts'][0]['fields'][0]['id'], rows[0]['atoms'][0]['target'])
        self.assertEqual(stats[0]['counts']['graded_hit'], .75)
        self.assertEqual(stats[0]['counts']['contradicted'], 1)
        self.assertEqual(stats[1]['counts']['raw'], 0)
        self.assertEqual(stats[1]['counts']['graded_total'], .75)

    def test_production_replay_accepts_an_unused_pilot_candidate(self):
        packet = fixture()
        did = packet['id']
        checksum = digest(packet)
        manifest = {'packets': {did: checksum}, 'pilot': [did]}
        with tempfile.TemporaryDirectory() as folder:
            work = Path(folder)
            root = work / 'adjudication' / did
            save(work / 'packets' / (did + '.json'), packet)
            review = assemble(packet, root / 'primary', ScriptedReviewer())
            save(root / 'complete.json', {'binding': digest([PROTOCOL, checksum]), 'pilot_issues': None,
                                         'result_hash': digest(review), 'result': review})
            self.assertEqual(playback(work, manifest, did), (packet, review))
            with self.assertRaisesRegex(ValueError, 'calibration has not finished'):
                verified_pilot_report(work, manifest, [did])

    def test_paired_bootstrap_uses_same_dialogue_draws(self):
        packet = fixture()
        with tempfile.TemporaryDirectory() as folder:
            review = assemble(packet, Path(folder), ScriptedReviewer())
        _, _, rows = score_dialogue(packet, review, {'first': {}, 'empty': {}})
        by_config, paired = bootstrap(['first', 'empty'], rows)
        self.assertEqual(by_config['first']['weighted_atomic_recall'], [1., 1.])
        self.assertEqual(by_config['empty']['mean_net_score'], [None, None])
        recall = next(r for r in paired if r['metric'] == 'weighted_atomic_recall')
        self.assertEqual((recall['95_low'], recall['95_high']), (1., 1.))

    def test_composite_scores_keep_conflicts_and_unsupported_parts(self):
        packet = fixture()
        with tempfile.TemporaryDirectory() as folder:
            review = assemble(packet, Path(folder), ScriptedReviewer())
        raw = packet['private']['raw'][0]
        fields = {f['id']: f for fact in review['facts'] for f in fact['fields']}
        review['claim_atoms']['c1'] = ['a1', 'a2']
        self.assertEqual(grade_prediction(raw, review, fields)['points'], -3)
        review['atoms']['a3'] = dict(review['atoms']['a2'], text='B settled on a date')
        review['decisions']['a3'] = dict(review['decisions']['a2'], evidence=[{'turn_id': 2, 'quote': 'date is undecided'}])
        review['claim_atoms']['c1'].append('a3')
        self.assertEqual(grade_prediction(raw, review, fields)['points'], -5)
        review['claim_atoms']['c1'].pop()
        review['decisions']['a2'].update(status='unresolved', contradiction=0, evidence=[])
        self.assertEqual(grade_prediction(raw, review, fields)['points'], .375)

    def test_report_files_replay_with_identical_hashes(self):
        packet = fixture()
        manifest = {'packets': {'test_1': 'test'}, 'inventory': {'predictions': 3, 'cells': 2}, 'configs': {
            'first': {'algorithm': 'first', 'family': 'first'},
            'empty': {'algorithm': 'empty', 'family': 'empty'},
        }}
        with tempfile.TemporaryDirectory() as staging:
            work = Path(staging)
            review = assemble(packet, work / 'checkpoints', ScriptedReviewer())
            with patch('isc113.reference_pool.score.playback', return_value=(packet, review)):
                left, right = work / 'left', work / 'right'
                left.mkdir()
                right.mkdir()
                self.assertEqual(build(left, work, manifest), build(right, work, manifest))
            with (left / 'configuration_metrics.csv').open(encoding='utf-8-sig', newline='') as handle:
                first, empty = list(csv.DictReader(handle))
            self.assertEqual(float(first['contradiction_rate']), 1 / 3)
            self.assertEqual(float(empty['weighted_atomic_recall']), 0)
            self.assertEqual(empty['mean_net_score'], '')


if __name__ == '__main__':
    unittest.main()
