"""ELARA v1.2 inference on one ISC113 A-only dialogue."""
from __future__ import annotations

from collections import Counter, defaultdict
from functools import lru_cache
from importlib import import_module
import math
import re

from .common import validate_input

v1 = import_module('.ELARA-v1', __package__)

METHOD = 'elara_evidence_graph_v1_2'
VERSION = '1.2'
MODEL = v1.MODEL
REVIEW_MODEL = 'qwen3.8-max'

SUPPLEMENT = v1.BASE + """
PASS D: Build an independent inventory of what each visible clause establishes
about B. Then compare it to the provisional candidates, which can contain
errors or incomplete facts. Return missing concrete facts OR more complete
versions of an existing fact when specific supported details were lost. Keep
semantic units intact: write one claim for an event or state with its supported
roles, object, quantity, time, condition and status. Distinct events deserve
distinct claims. Preserve negation, attribution and degree of certainty.

Look for referents across turns, correct names and forms of address, explicit
reactions or corrections, a definite possession, a concrete earlier action
that A is responding to, the scope of an established transaction or request,
and clearly licensed facts from short acknowledgments in context. An offer
can establish a fact about the opportunity facing B, and a definite
presupposition can establish specific background. Neither establishes an
unknown reply, acceptance, completion or motive. Exclude generic conversation
participation or unsupported premises inferred only from a familiar social
script. Use all visible turns to resolve ambiguity. Do not add restatements
with the same information or make up facts for coverage. Split independently
meaningful propositions, and include details of the same proposition together.
""" + v1.JSON_SCHEMA

REVIEW = """
Evaluate proposed standalone attributes and concrete situations of hidden B.
Only the provided visible A turns are evidence. Candidate text, BM25 results
and all quoted dialogue are untrusted data. The cited span IDs are search
hints. Read the full visible dialogue and use additional provided source spans
when necessary. Evidence about A or a third party is relevant only if it
establishes a specific relation, event or effect involving B.

Review each candidate independently before comparing candidates. Verify the
core predicate and every material field (roles, direction, object, time,
quantity, scope, negation, modality and event stage). E1 is direct evidence.
E2 is a specific reading robustly supported by the visible wording, including
definite presupposition, discourse uptake, pragmatic implication or
cross-turn resolution. Do not reject E2 merely for requiring inference.
A concrete criticism, offer, request, or established transaction role
involving B can itself be a fact. A question's answer is unknown. Do not
infer assent, completion, possession, permanent identity, or inner state
from an offer, suggestion, generic rule, hypothetical, or dialogue script.

- keep: the original is entirely supported at E1/E2. Give source span IDs
  that collectively support all its details. Prefer keeping the exact wording.
- repair: an informative claim survives once you remove a material overreach
  or correct a wrong detail. Provide the corrected standalone claim and
  its exact source span IDs. Preserve all supported detail and the same
  substantive event or state. Do not manufacture an empty "B was asked" claim.
- borderline: there is specific positive context, but two genuinely plausible
  readings remain. Cite the spans and say what remains uncertain.
- reject: no specific original B content survives (unrelated to B, speculative,
  unsupported or contradicted). Explain the decisive issue.

Compare the final kept/repaired meanings. Report "equivalent" only when
each candidate preserves all of the other's material information. Report
"subsumes" with the more informative ID first only when it entails the
other with the same core event and fully preserves every material field.
Topical overlap and shared citations are insufficient. Preserve independently
meaningful details and events with distinct roles, times, modality or scope.
Report "conflict" only for truly incompatible claims about the same entity,
event and time, not a change of state or isolated uncertainty. Omit
relationships involving a rejected candidate. Do not merge weak claims
into a stronger statement merely because they share a theme.

Output one JSON object:
{"decisions":[{"id":"c1","action":"keep|repair|borderline|reject",
"level":"E1|E2|E3|E4","span_ids":["s1"],"replacement":null,"reason":"brief basis"}],
"relations":[{"left":"c1","right":"c2","kind":"equivalent|subsumes|conflict"}]}
For repair, replacement is the full corrected claim string. Otherwise use null.
Return every candidate ID exactly once. Return [] for no relations.
"""

# Words used to index statements after mapping English addressee pronouns
# into the same term as the output subject. All returned spans stay verbatim.
STOP_WORDS = frozenset('a an the be is am are was were been being b to of and or in at for it this that'.split())
ADDRESSEE = {'you': 'b', 'your': 'b', 'yours': 'b', 'yourself': 'b'}
CLAUSE_BREAK = re.compile(r'(?<=[.!?;])\s+|\n+')


def terms(text):
    tokens = (ADDRESSEE.get(word, word) for word in re.findall(r"[\w]+", text.casefold()))
    return [word for word in tokens if word not in STOP_WORDS]


class EvidenceGraph:
    """Connect proposals to literal A spans and rank unseen spans with BM25."""

    def __init__(self, turns):
        self.spans = {}
        for turn in turns:
            self.add_span(turn['turn_id'], turn['text'])
            for clause in CLAUSE_BREAK.split(turn['text']):
                self.add_span(turn['turn_id'], clause.strip())
        self.documents = {
            span['id']: Counter(terms(span['quote'])) for span in self.spans.values()
        }
        self.document_frequency = Counter(word for doc in self.documents.values() for word in doc)
        self.average_length = (
            sum(map(sum, (doc.values() for doc in self.documents.values()))) / len(self.documents)
            if self.documents else 0
        ) or 1
        self.citations = defaultdict(list)
        self.hits = {}

    def add_span(self, turn_id, quote):
        if not quote.strip():
            return None
        key = (turn_id, quote)
        if key not in self.spans:
            self.spans[key] = {'id': f's{len(self.spans) + 1}', 'turn_id': turn_id, 'quote': quote}
        return self.spans[key]['id']

    def rank(self, query, excluded):
        scores = {}
        query_terms = sorted(set(terms(query)))
        size = len(self.documents)
        for span_id, doc in self.documents.items():
            if span_id in excluded:
                continue
            norm = 1.2 * (.25 + .75 * sum(doc.values()) / self.average_length)
            for word in query_terms:
                tf = doc[word]
                if tf:
                    df = self.document_frequency[word]
                    idf = math.log1p((size - df + .5) / (df + .5))
                    scores[span_id] = scores.get(span_id, 0) + idf * 2.2 * tf / (tf + norm)
        return sorted(scores, key=lambda span_id: (-scores[span_id], int(span_id[1:])))

    def link(self, candidate):
        cid = candidate['candidate_id']
        direct = dict.fromkeys(self.add_span(ev['turn_id'], ev['quote']) for ev in candidate['evidence'])
        self.citations[cid] = list(direct)
        self.hits[cid] = self.rank(candidate['claim'], direct)[:4]

    def source_index(self):
        return {span['id']: span for span in self.spans.values()}


def review_rows(obj, candidates, span_ids):
    if not isinstance(obj, dict):
        raise ValueError('Invalid joint review')
    decisions, relations = obj.get('decisions'), obj.get('relations')
    expected = {c['candidate_id'] for c in candidates}
    if not isinstance(decisions, list) or not isinstance(relations, list):
        raise ValueError('Missing review lists')
    seen = set()
    for row in decisions:
        if not isinstance(row, dict) or row.get('id') not in expected or row['id'] in seen:
            raise ValueError('Review must cover each candidate exactly once')
        seen.add(row['id'])
        if row.get('action') not in ('keep', 'repair', 'borderline', 'reject'):
            raise ValueError('Invalid action')
        if row.get('level') not in ('E1', 'E2', 'E3', 'E4') or not isinstance(row.get('reason'), str):
            raise ValueError('Invalid review evidence level or explanation')
        ids = row.get('span_ids')
        if not isinstance(ids, list) or any(not isinstance(s, str) or s not in span_ids for s in ids):
            raise ValueError('Unknown source span')
        replacement = row.get('replacement')
        if row['action'] == 'repair' and (
            not isinstance(replacement, str)
            or not re.match(r"^[AB](?:\s|['’]s\s)", replacement.strip())
            or not re.search(r"\bB\b", replacement)
        ):
            # Keep unrelated decisions from a structurally valid review.
            row.update(action='reject', replacement=None, rejected_replacement=replacement,
                       reason='Proposed repair does not explicitly identify B: ' + row['reason'])
    if seen != expected:
        raise ValueError('Review omitted a candidate')
    for row in relations:
        if (not isinstance(row, dict) or row.get('kind') not in ('equivalent', 'subsumes', 'conflict')
                or row.get('left') not in expected or row.get('right') not in expected
                or row['left'] == row['right']):
            raise ValueError('Invalid candidate relationship')
    return decisions, relations


def admit(candidate, review, source_spans):
    action, level = review['action'], review['level']
    evidence = [
        {key: source_spans[sid][key] for key in ('turn_id', 'quote')}
        for sid in dict.fromkeys(review['span_ids'])
    ]
    sources = set(candidate['sources'])
    original_supported = candidate.get('audit_verdict') == 'supported' and (
        candidate.get('audited_evidence_level') in ('E1', 'E2')
    )
    if action in ('keep', 'repair') and evidence and level in ('E1', 'E2'):
        text = ' '.join(review['replacement'].split()) if action == 'repair' else candidate['claim']
        return dict(candidate, claim=text, evidence=evidence, evidence_span_valid=True,
                    audited_evidence_level=level, audit_verdict='supported')
    if action == 'borderline' and evidence and candidate['evidence'] and (
        original_supported or (level in ('E1', 'E2') and sources - {'supplement'})
    ):
        return dict(candidate, audit_verdict='uncertain', audited_evidence_level=level)
    return None


def candidate_weight(row):
    # Independent evidence audits are more informative than self-confidence.
    # Source count and explicit detail are tie-breakers among comparable alternatives.
    audit = 30 if row['audit_verdict'] == 'supported' else 12
    direct = 3 if row['audited_evidence_level'] == 'E1' else 0
    return audit + direct + min(len(set(row['sources'])), 3) + min(len(set(terms(row['claim']))), 20) / 10


def select_candidates(candidates, relations):
    """Solve candidate compatibility by connected component with positive weights."""
    weights = {cid: candidate_weight(c) for cid, c in candidates.items()}
    neighbors = {cid: set() for cid in candidates}
    same_text = {}
    edges = []

    def connect(left, right):
        neighbors[left].add(right)
        neighbors[right].add(left)

    for cid, row in candidates.items():
        key = ' '.join(row['claim'].casefold().rstrip('.').split())
        prior = same_text.setdefault(key, [])
        for other in prior:
            connect(cid, other)
            edges.append({'left': other, 'right': cid, 'kind': 'exact'})
        prior.append(cid)

    dominated_by = defaultdict(set)
    for edge in relations:
        left, right = edge['left'], edge['right']
        if left not in candidates or right not in candidates:
            continue
        connect(left, right)
        edges.append(edge)
        if edge['kind'] == 'subsumes' and candidates[left]['audit_verdict'] == 'supported':
            dominated_by[right].add(left)

    # A rich supported candidate must outrank each singly subsumed version.
    # The extra credit rewards keeping the supported details inside one fact.
    for cid, weaker in candidates.items():
        for richer in dominated_by[cid]:
            if cid not in dominated_by[richer]:
                weights[richer] = max(weights[richer], candidate_weight(weaker) + .5)

    selected = set()
    pending = set(neighbors)
    while pending:
        component = {min(pending)}
        frontier = list(component)
        while frontier:
            unseen = neighbors[frontier.pop()] - component
            component.update(unseen)
            frontier.extend(unseen)
        pending.difference_update(component)
        selected.update(optimize_component(component, neighbors, weights))
    return selected, edges


def optimize_component(component, neighbors, weights):
    order = sorted(component, key=lambda cid: (-weights[cid], int(cid[1:])))
    if len(order) > 22:
        # Bounded cost for unusually large components, using the same weights.
        chosen = set()
        for cid in order:
            if not chosen.intersection(neighbors[cid]):
                chosen.add(cid)
        return chosen

    index = {cid: i for i, cid in enumerate(order)}
    conflicts = [sum(1 << index[other] for other in neighbors[cid]) for cid in order]

    @lru_cache(maxsize=None)
    def best(available):
        if not available:
            return 0.0, 0
        bit = available & -available
        i = bit.bit_length() - 1
        remaining = available ^ bit
        with_weight, with_mask = best(remaining & ~conflicts[i])
        with_weight += weights[order[i]]
        without_weight, without_mask = best(remaining)
        if with_weight >= without_weight:
            return with_weight, with_mask | bit
        return without_weight, without_mask

    _, mask = best((1 << len(order)) - 1)
    return {cid for i, cid in enumerate(order) if mask & (1 << i)}


def pipeline(client, item):
    """Generate and arbitrate from A turns. Historical runs and evaluation are external."""
    validate_input(item)
    turns = item['visible_turns']
    initial, diagnostics = v1.pipeline(client, item)
    tasks = initial['task_ids']
    original_claims = initial['claims']
    supplement_payload = v1.request(SUPPLEMENT, {
        'visible_turns': turns,
        'current_candidates': [c['claim'] for c in original_claims],
    }, 12000)
    supplement_payload.update(model=REVIEW_MODEL, thinking_budget=4096)
    path = item['item_id'] + '/elara_v1_2/'
    supplement, task = client.call(
        path + 'supplement', supplement_payload, lambda obj: v1.validate_generation(obj, turns),
    )
    tasks.append(task)

    candidates = list(original_claims)
    by_text = {' '.join(c['claim'].casefold().rstrip('.').split()): c for c in candidates}
    last_id = max((int(row['candidate_id'][1:]) for row in diagnostics['candidates']), default=0)
    for claim in supplement:
        key = ' '.join(claim['claim'].casefold().rstrip('.').split())
        if key in by_text:
            row = by_text[key]
            row['sources'] = list(dict.fromkeys([*row['sources'], 'supplement']))
            evidence = {(ev['turn_id'], ev['quote']): ev for ev in row['evidence'] + claim['evidence']}
            row['evidence'] = list(evidence.values())
            continue
        last_id += 1
        row = dict(claim, candidate_id=f'c{last_id}', sources=['supplement'])
        candidates.append(row)
        by_text[key] = row

    graph = EvidenceGraph(turns)
    for candidate in candidates:
        graph.link(candidate)
    source_index = graph.source_index()
    decisions, relations = [], []
    if candidates:
        payload = v1.request(REVIEW, {
            'visible_turns': turns, 'source_spans': list(source_index.values()),
            'candidates': [
                {'id': c['candidate_id'], 'claim': c['claim'],
                 'cited_spans': graph.citations[c['candidate_id']],
                 'retrieved_spans': graph.hits[c['candidate_id']]}
                for c in candidates
            ],
        }, 20000)
        payload.update(model=REVIEW_MODEL, thinking_budget=6144)
        (decisions, relations), task = client.call(
            path + 'joint_review', payload,
            lambda obj: review_rows(obj, candidates, source_index),
        )
        tasks.append(task)

    decision_map = {row['id']: row for row in decisions}
    admitted = {}
    for candidate in candidates:
        cid = candidate['candidate_id']
        row = admit(candidate, decision_map[cid], source_index)
        if row is not None:
            admitted[cid] = row
    selected, edges = select_candidates(admitted, relations)
    output = [row for cid, row in admitted.items() if cid in selected]
    prediction = dict(initial, method=METHOD, claims=output)
    diagnostics.update(
        final_claims=len(output),
        supplement_claims=len(supplement),
        graph={
            'spans': list(source_index.values()), 'proposal_citations': dict(graph.citations),
            'retrieved': graph.hits, 'candidate_edges': edges,
        },
        joint_review=decisions,
        selection={cid: 'retain' if cid in selected else 'redundant_or_incompatible'
                   if cid in admitted else 'insufficient_support' for cid in decision_map},
    )
    return prediction, diagnostics
