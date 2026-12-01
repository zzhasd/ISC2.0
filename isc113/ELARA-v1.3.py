"""ELARA v1.3. Broad A-only proposals followed by joint evidence review."""

from __future__ import annotations

from importlib import import_module
import re

from .common import validate_input

_v1 = import_module('.ELARA-v1', __package__)
METHOD = 'elara_evidence_lattice_v1_3'
VERSION = '1.3'
MODEL = _v1.MODEL
_B_SUBJECT = re.compile(r"^B(?:\s+|['’]s\s+)")

GAP_SCAN = _v1.BASE + """
PASS C: Read all original turns, including turns already cited, as an
independent coverage check. Existing candidates are fallible hypotheses.
Return overlooked, independently useful B facts and more complete versions
of incomplete candidates. Ask what a reader would still need to know about
the concrete event or relation: who does what to whom, the specific object,
purpose, recipient, restriction, timing, location, amount and state. Recover
material source-backed details that belong to the SAME event in that claim.
Use multiple turns where they jointly establish the referent or event state.
Look in subordinate clauses, possessives, continuations, corrections and
concrete offers, obligations, arrangements or requests. Preserve the
direction of the relationship. A concrete offer to B can establish what B
was offered. It cannot establish acceptance. Check each definite
presupposition for what it actually projects. Skip paraphrases that add
nothing and conversational filler. Do not assume any unseen reply.
""" + _v1.JSON_SCHEMA

REVIEW = _v1.BASE + """
PASS D: Produce the final set of source-supported facts. Review the proposals
jointly, using ONLY the A turns as evidence. The proposals may be wrong.

1. Check the actor, recipient, possessed entity and referents. Distinguish
   what A did, what B did and what concretely happened to or was offered to B.
   Discard A-only or third-party-only descriptions and empty dialogue states.
2. Preserve exact polarity, quantifiers, time, location, object and state.
   A plan, obligation, request or conditional never establishes completion.
   A yes/no or wh-question does not establish its unknown answer. Preserve
   content separately asserted or definitely presupposed in that question.
3. Keep direct facts and strong E2 inferences supported by specific wording,
   resolved references or converging context. If a concrete alternative
   consistent with A makes a claim false, keep a narrower supported version
   when one is informative. Do not reject a sound inference just because it
   requires several A turns or came from only one proposal.
4. When proposals cover the same subject, event and relation, keep the
   most complete supported one. Merge complementary details of that event
   only if all details are independently supported AND refer to that event.
   Preserve different events and independently meaningful properties even
   if they share a quote. Avoid both near-duplicate paraphrases and bundling
   unrelated facts. Use a standalone B-centered sentence with resolved
   references. No target count. Empty output is valid.

Return only JSON with two lists:
{"keep":["c1"],"revise":[{"candidate_ids":["c2","c3"],"claim":"B ...",
"attribute":"short canonical attribute","certainty":"asserted|qualified",
"mechanism":"explicit|presupposition|coreference|causal|cross_turn",
"confidence":0.8,"evidence":[{"turn_id":1,"quote":"EXACT original substring"}]}]}
Use keep only if the original sentence is complete and its citations support
the whole sentence. Use revise to repair scope, fill missing material detail,
or consolidate the same event. Cite all turns needed to support a revision.
Every published sentence must start with B or B's. Use existing IDs only
and list each at most once across the two lists. Omit rejected and redundant
proposals. Do not publish unlinked or unsupported sentences.
"""

RECOVER = _v1.BASE + """
PASS E: Independently check what the draft fails to communicate. Read each A
turn from the beginning before comparing its content with the draft. The draft
is a fallible checklist. Pay separate attention to:
- Directly described B actions, states, possessions, experiences and relations,
  including information in modifiers and subordinate clauses.
- Probative responses by A to context already visible in other A turns:
  resolved entities, acknowledgments, corrections, definite prior events and
  salient concrete plans or transaction roles supported by the whole exchange.
  State only the content warranted by A. No invented intermediate replies.
- Specific offers, arrangements, obligations, assignments and interactions
  involving B. Keep the actual status (e.g. offered, required, scheduled, or
  completed) and direction. Preserve the service, object, quantity, place and
  time where known. Bare questions and generic eligibility establish nothing.

Add a distinct fact if a reader could accept every draft sentence while still
missing that fact. For the same predicate and episode, extend a draft sentence
instead if the original omitted a material detail. A replacement must preserve
the full supported content of that sentence and add a grounded qualifier.
Do not list paraphrases or facts supported only by topic or dialogue genre.
Use self-contained sentences starting with B or B's and cite every A span
needed to establish each complete sentence. Return only the claims schema
below. Add a field "replaces" to each row, with the corresponding draft ID
for a replacement or null for a distinct new fact. Never replace the same
ID twice. The draft can be complete, in which case return an empty list.
""" + _v1.JSON_SCHEMA


def _claim_key(text):
    # Keep punctuation within numbers and expressions such as "don't".
    return ' '.join(text.casefold().split()).rstrip('.!?')


def _unite(groups):
    candidates = {}
    rejected = []
    for stage, claims in groups:
        for claim in claims:
            if not claim['evidence_span_valid']:
                rejected.append({'stage': stage, 'claim': claim['claim']})
                continue
            key = _claim_key(claim['claim'])
            if key not in candidates:
                candidates[key] = dict(claim, sources=[stage], evidence=list(claim['evidence']))
                continue
            original = candidates[key]
            if stage not in original['sources']:
                original['sources'].append(stage)
            original['evidence'].extend(
                quote for quote in claim['evidence'] if quote not in original['evidence']
            )
    return list(candidates.values()), rejected


def _selection(obj, candidates, turns):
    if not isinstance(obj, dict) or set(obj) != {'keep', 'revise'}:
        raise ValueError('Expected keep and revise lists')
    keep, revise = obj['keep'], obj['revise']
    if not isinstance(keep, list) or not isinstance(revise, list):
        raise ValueError('Expected keep and revise lists')
    used = set()

    def link(ids):
        if not isinstance(ids, list) or not ids:
            raise ValueError('Expected candidate IDs')
        for cid in ids:
            if not isinstance(cid, str) or cid not in candidates or cid in used:
                raise ValueError('Unknown or repeated candidate ID')
            used.add(cid)

    selections = []
    for cid in keep:
        link([cid])
        selections.append(([cid], candidates[cid]))
    for row in revise:
        if not isinstance(row, dict):
            raise ValueError('Expected revision object')
        ids = row.get('candidate_ids')
        link(ids)
        claim, = _v1.validate_generation({'claims': [row]}, turns)
        selections.append((ids, claim))

    output = {}
    invalid = []
    for ids, claim in selections:
        if not claim['evidence_span_valid'] or not _B_SUBJECT.match(claim['claim']):
            invalid.append({'candidate_ids': ids, 'claim': claim['claim']})
            continue
        key = _claim_key(claim['claim'])
        sources = list(dict.fromkeys(s for cid in ids for s in candidates[cid]['sources']))
        if key in output:
            prior = output[key]
            prior['proposal_ids'].extend(ids)
            prior['sources'].extend(s for s in sources if s not in prior['sources'])
            continue
        output[key] = dict(claim, sources=sources, proposal_ids=ids)

    # Stable output order is independent of the model's ordering of keep/revise.
    ordered = sorted(output.values(), key=lambda c: min(int(cid[1:]) for cid in c['proposal_ids']))
    return ordered, invalid


def draft_pipeline(client, item):
    """Generate and jointly review proposals from the three extraction routes."""
    validate_input(item)
    turns = item['visible_turns']
    name = item['item_id']
    base = {'visible_turns': turns, 'target': 'hidden B, unseen partner'}
    tasks = []
    groups = []

    def call(stage, prompt, data, validate):
        result, task_id = client.call(
            f'{name}/elara_v1_3/{stage}', _v1.request(prompt, data), validate
        )
        tasks.append(task_id)
        return result

    def generate(stage, prompt, data):
        claims = call(stage, prompt, data, lambda obj: _v1.validate_generation(obj, turns))
        groups.append((stage, claims))

    generate('explicit', _v1.EXPLICIT, base)
    generate('implicit', _v1.IMPLICIT, base)
    candidates, _ = _unite(groups)
    generate('gap_scan', GAP_SCAN, dict(base, existing_claims=[c['claim'] for c in candidates]))
    candidates, invalid_proposals = _unite(groups)
    by_id = {f'c{i}': dict(c, candidate_id=f'c{i}') for i, c in enumerate(candidates, 1)}
    claims, invalid_selections = [], []
    if by_id:
        review = [{k: c[k] for k in ('candidate_id', 'claim', 'evidence')} for c in by_id.values()]
        claims, invalid_selections = call(
            'review', REVIEW, dict(base, candidates=review),
            lambda obj: _selection(obj, by_id, turns),
        )

    prediction = {k: item[k] for k in ('item_id', 'dialogue_id', 'direction', 'dataset')}
    prediction.update(method=METHOD, claims=claims, task_ids=tasks)
    diagnostics = {
        'item_id': name,
        'stages': {stage: len(rows) for stage, rows in groups},
        'candidates': list(by_id.values()),
        'invalid_proposals': invalid_proposals,
        'invalid_selections': invalid_selections,
        'final_claims': len(claims),
        'api_task_ids': tasks,
    }
    return prediction, diagnostics


def _recovery(obj, draft, turns):
    validated = _v1.validate_generation(obj, turns)
    replacements, additions, rejected = {}, [], []
    seen = set()
    for raw, claim in zip(obj['claims'], validated):
        did = raw.get('replaces')
        if did is not None:
            if not isinstance(did, str) or did not in draft or did in seen:
                raise ValueError('Unknown or repeated draft ID in recovery')
            seen.add(did)
        if not claim['evidence_span_valid'] or not _B_SUBJECT.match(claim['claim']):
            rejected.append({'replaces': did, 'claim': claim['claim']})
            continue
        if did is None:
            additions.append(dict(claim, sources=['recovery']))
        else:
            replacements[did] = dict(
                claim, sources=[*draft[did]['sources'], 'recovery'],
                proposal_ids=draft[did]['proposal_ids'], replaces=did,
            )
    return replacements, additions, rejected


def complete_draft(client, item, prediction, diagnostics):
    """Recover omitted facts and upgrade incomplete descriptions using only A."""
    validate_input(item)
    turns = item['visible_turns']
    draft = {f'd{i}': c for i, c in enumerate(prediction['claims'], 1)}
    view = [{'draft_id': did, 'claim': c['claim']} for did, c in draft.items()]
    (replacements, additions, rejected), task_id = client.call(
        f"{item['item_id']}/elara_v1_3/recovery",
        _v1.request(RECOVER, {'visible_turns': turns, 'draft': view}),
        lambda obj: _recovery(obj, draft, turns),
    )
    output = {}
    for did, claim in draft.items():
        update = replacements.get(did, claim)
        key = _claim_key(update['claim'])
        if key in output:
            update, key = claim, _claim_key(claim['claim'])
        output.setdefault(key, update)
    for claim in additions:
        output.setdefault(_claim_key(claim['claim']), claim)

    claims = list(output.values())
    task_ids = [*prediction['task_ids'], task_id]
    return dict(prediction, claims=claims, task_ids=task_ids), dict(
        diagnostics,
        draft_claims=len(draft),
        recovery={'replacements': len(replacements), 'additions': len(additions), 'rejected': rejected},
        final_claims=len(claims),
        api_task_ids=task_ids,
    )


def pipeline(client, item):
    """Return an ISC113 prediction and trace at the original inference settings."""
    return complete_draft(client, item, *draft_pipeline(client, item))
