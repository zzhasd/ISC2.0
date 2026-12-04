"""A-only ISC113 extraction with indexed source cues and constrained repair."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
import re

from . import AgenticEvidence as common
from .client import Client
from .common import digest, filehash, freeze, read, run_folder, save, validate_input


METHOD = "agentic_cue_graph_v3"
WINDOW = 4
CUE_TYPES = ("statement", "embedded", "presupposition", "discourse", "reference", "constraint")
CUE_SCAN = common.RULES + """
Index observable source cues. Inspect every focus turn, clause by clause.
Find direct statements, embedded content inside questions or offers, definite
presuppositions, concrete responses or corrections, cross-turn references,
and restrictions on a concrete event. Index distinct clauses separately,
including secondary clauses that could support their own B proposition.
For now record the A evidence only. Never put a guessed B utterance or an
inferred answer inside the cue text. Copy short contiguous verbatim quotes.
Prioritize precision of the spans, without assuming a cue will lead to a fact.
Return {"cues":[{"turn_id":1,"quote":"exact source substring",
"kind":"statement|embedded|presupposition|discourse|reference|constraint"}]}.
Only focus turn IDs can appear. Return an empty list when appropriate.
"""

PROPOSE = common.RULES + """
Use every focused source cue as a separate opportunity to extract facts.
Build a factual frame around each specific event, statement or state involving
B. First write its core. Then look for separately informative event fields
whose text still names the event: time, recipient, object, channel, amount,
prior state, purpose, or condition. Do not list several versions of one field.
A real temporal or purpose relation is independently informative even when
the same quote also licenses the core. Keep exact, necessary arguments.
Consider presupposed prior actions, concrete likely responses inferred from
the form or content of A's uptake, and attributed opinions. Distinguish the
observable uptake A performs from whatever B may have contributed. A normal
script or general context alone does not establish a fact. Prefer a truthful
common scope where plausible alternative replies differ in the details.
Connect each claim to the smallest jointly helpful set of cue IDs, including
other turns when needed, and include at least one focused cue per claim.
Use the cue IDs as evidence. Never output or invent independent quote text.
Return only {"claims":[{"claim":"B ...","level":"E1|E2|E3","cue_ids":["s1"],
"kind":"core|time|place|participant|object|amount|purpose|condition|status",
"basis":"how the cue licenses the claim",
"alternative":"a specific competing context for E3, otherwise empty"}]}.
"""

ADVERSARY = common.RULES + """
Verify each candidate independently against full original A context. Then
challenge the single weakest material claim field with a concrete alternative:
try swapping agency, possession, relationship, offer/request direction, event
status, modality, time, number, or scope while keeping the A text natural.
Separate three cases:
- A licenses all material fields strongly. Keep a precise assertion.
- A favors a particular hypothesis and still leaves a credible alternative.
  Keep a qualified claim only if the selected cues discriminate that hypothesis.
- A licenses only a topic or multiple possibilities without a directional
  clue, or shows a specific mismatch. Drop unless a narrower independently
  meaningful proposition has an A witness.
Keep strongly licensed implied facts when they need a bridge across turns.
Cite the triggering clause and the bridge together. A specific route to
repair is an observable cue supporting the new, narrower proposition. A
hedge alone cannot rescue an unsupported detail or contradicted core. Reject
generic dialogue participation, title-to-identity jumps and unknown answers.
Keep exact text on accept. Group true paraphrases as one claim but preserve
independently useful event fields. Use only supplied source cue IDs. Never
invent an ID or borrow evidence only because it occurs in the same turn.
Return {"reviews":[{"id":"c1","action":"accept|repair|drop",
"counterexample":"one concrete alternative or why the source rules it out",
"result":null}]}. Return each ID once. Result is null only on drop. Otherwise
result is {"claim":"B ...","level":"E1|E2|E3","cue_ids":["s1"],
"kind":"core|time|place|participant|object|amount|purpose|condition|status",
"basis":"why these cues support the wording",
"alternative":"a specific competing context for E3, otherwise empty"}.
"""

RECHECK = common.RULES + """
Independently check these changed propositions against the original A turns
and the proposed evidence. Prior candidates and earlier reasoning are hidden.
Check whether the selected evidence jointly supports all material fields at
the strength stated. E3 requires a concrete clue favoring the exact hypothesis
and an explicit qualifier. Reject proposals where an unstated reply would be
required for the event, participant roles, polarity or any material condition.
Return only {"checks":[{"id":"c1","supported":true,"reason":"short source reason"}]}.
Return every ID exactly once.
"""

FIELD_TYPES = set("core time place participant object amount purpose condition status".split())


def read_cues(output, turns, focus):
    if not isinstance(output, dict) or not isinstance(output.get("cues"), list):
        raise ValueError("Expected cues")
    cues = []
    for row in output["cues"]:
        if not isinstance(row, dict):
            continue
        tid, text, kind = row.get("turn_id"), row.get("quote"), row.get("kind")
        if type(tid) is not int or tid not in focus or not isinstance(text, str) or not text.strip():
            continue
        aligned = common.align_quote(text.strip(), turns[tid])
        if aligned and kind in CUE_TYPES:
            cues.append(dict(turn_id=tid, quote=aligned, kind=kind))
    return cues


def checked_claim(row, cues, turns, focus=None, *, require_hedge=True):
    if not isinstance(row, dict) or not isinstance(row.get("cue_ids"), list) or row.get("kind") not in FIELD_TYPES:
        raise ValueError("Claim needs a field type and source cue IDs")
    ids = row["cue_ids"]
    if not ids or any(not isinstance(cid, str) or cid not in cues for cid in ids):
        raise ValueError("Unknown source cue")
    ids = list(dict.fromkeys(ids))
    if focus is not None and not any(cues[cid]["turn_id"] in focus for cid in ids):
        raise ValueError("No focused source cue")
    evidence = [{k: cues[cid][k] for k in ("turn_id", "quote")} for cid in ids]
    claim = common.checked_claim(dict(row, evidence=evidence), turns, require_hedge=require_hedge)
    return dict(claim, cue_ids=ids, kind=row["kind"])


def read_claims(output, cues, turns, focus):
    if not isinstance(output, dict) or not isinstance(output.get("claims"), list):
        raise ValueError("Expected source-indexed claims")
    valid = []
    for row in output["claims"]:
        try:
            valid.append(checked_claim(row, cues, turns, focus, require_hedge=False))
        except ValueError:
            continue
    return valid


def checked_ids(output, key, requested):
    if not isinstance(output, dict) or not isinstance(output.get(key), list):
        raise ValueError(f"Expected {key}")
    rows = {}
    for row in output[key]:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            raise ValueError("Output row needs an ID")
        cid = row["id"]
        if cid not in requested or cid in rows:
            raise ValueError("Unknown or repeated ID")
        rows[cid] = row
    if rows.keys() != requested.keys():
        raise ValueError("Some requested IDs are missing")
    return rows


def read_reviews(output, requested, cues, turns):
    reviews = {}
    for cid, row in checked_ids(output, "reviews", requested).items():
        action, alternative = row.get("action"), row.get("counterexample")
        if action not in ("accept", "repair", "drop") or not isinstance(alternative, str) or not alternative.strip():
            raise ValueError("Review needs a ruling and counterfactual")
        result = None
        if action != "drop":
            try:
                result = checked_claim(row.get("result"), cues, turns)
            except ValueError as exc:
                action, alternative = "drop", f"Invalid result: {exc}"
            else:
                if result["claim"] != requested[cid]["claim"]:
                    action = "repair"
        reviews[cid] = dict(action=action, counterexample=alternative, result=result)
    return reviews


def read_checks(output, requested):
    checks = checked_ids(output, "checks", requested)
    for row in checks.values():
        if type(row.get("supported")) is not bool or not isinstance(row.get("reason"), str) or not row["reason"].strip():
            raise ValueError("Independent check needs a verdict and source reason")
    return checks


def pipeline(client, item):
    validate_input(item)
    visible = item["visible_turns"]
    turns = {turn["turn_id"]: turn["text"] for turn in visible}
    ordered = list(turns)
    windows = [ordered[i:i + WINDOW] for i in range(0, len(ordered), WINDOW)]
    tasks = {}

    def call(name, prompt, data, validate):
        logical = f"{item['dialogue_id']}:cue_graph:{name}"
        request = common.payload(prompt, data)
        request["messages"][1]["content"] = json.dumps(data, ensure_ascii=False, sort_keys=True)
        try:
            result, tasks[name] = client.call(logical, request, validate)
        except RuntimeError as exc:
            if str(exc) != f"Attempt limit exceeded: {logical}":
                raise
            request["messages"][0]["content"] += (
                "\nYour previous response failed validation. Return the exact JSON structure and cover every requested ID."
            )
            result, tasks[name] = client.call(logical + ":format_retry", request, validate)
        return result

    # Full-turn anchors are always present, so an omitted cue cannot remove a turn.
    observed = {(t["turn_id"], t["text"], "context") for t in visible if t["text"].strip()}
    for i, group in enumerate(windows, 1):
        got = call(f"cue_scan_{i}", CUE_SCAN, {"visible_turns": visible, "focus_turn_ids": group},
                   lambda output: read_cues(output, turns, group))
        observed.update((row["turn_id"], row["quote"], row["kind"]) for row in got)
    cues = {f"s{i}": dict(turn_id=tid, quote=quote, kind=kind)
            for i, (tid, quote, kind) in enumerate(sorted(observed), 1)}
    source = {"visible_turns": visible, "source_cues": [dict(row, id=cid) for cid, row in cues.items()]}

    hypotheses = {}
    for i, group in enumerate(windows, 1):
        found = call(f"extract_fields_{i}", PROPOSE, dict(source, focus_turn_ids=group),
                     lambda output: read_claims(output, cues, turns, group))
        for row in found:
            key = common.norm(row["claim"])
            if key not in hypotheses:
                hypotheses[key] = row
            else:
                current = hypotheses[key]
                current["cue_ids"] = list(dict.fromkeys(current["cue_ids"] + row["cue_ids"]))
    indexed = {f"c{i}": row for i, row in enumerate(hypotheses.values(), 1)}

    reviews, rechecks = {}, {}
    cids = list(indexed)
    for i, start in enumerate(range(0, len(cids), 9), 1):
        group = {cid: indexed[cid] for cid in cids[start:start + 9]}
        # Hide proposer labels, rationale and evidence tier from the adversary.
        candidates = [dict(id=cid, claim=row["claim"], cue_ids=row["cue_ids"]) for cid, row in group.items()]
        result = call(f"counterfactual_{i}", ADVERSARY, dict(source, candidates=candidates),
                      lambda output: read_reviews(output, group, cues, turns))
        reviews.update(result)
        repairs = {cid: row["result"] for cid, row in result.items() if row["action"] == "repair"}
        if repairs:
            modified = [dict(id=cid, claim=row["claim"], evidence=row["evidence"]) for cid, row in repairs.items()]
            rechecks.update(call(f"verify_repairs_{i}", RECHECK, {"visible_turns": visible, "candidates": modified},
                                 lambda output: read_checks(output, repairs)))

    final = {}
    for cid, row in reviews.items():
        if row["action"] == "drop" or (cid in rechecks and not rechecks[cid]["supported"]):
            continue
        claim = row["result"]
        final.setdefault(common.norm(claim["claim"]), claim)
    claims = [dict(claim=row["claim"], attribute=row["kind"],
                   certainty="qualified" if common.HEDGE.search(row["claim"]) else "asserted",
                   evidence=row["evidence"]) for row in final.values()]
    prediction = {key: item[key] for key in ("item_id", "dialogue_id", "dataset", "direction")}
    prediction.update(method=METHOD, claims=claims)
    trace = dict(tasks=tasks, source_cues=cues, proposals=indexed, reviews=reviews, repair_checks=rechecks,
                 levels=dict(Counter(row["level"] for row in final.values())))
    return prediction, trace


def infer(run_id, size, workers):
    if not 1 <= workers <= 12:
        raise ValueError("Workers must be between 1 and 12")
    root = run_folder(run_id)
    scope = read(root / "scope.json")
    ids = scope["dialogue_ids"]
    if (set(scope) != {"dialogue_ids"} or len(ids) != 100 or len(set(ids)) != 100
            or any(not re.fullmatch(r"(?:train|validation|test)_\d+", did) for did in ids)):
        raise ValueError("Scope must contain 100 unique dialogue IDs")
    items = {row["dialogue_id"]: validate_input(row) for row in read(common.A_INPUT)}
    binding = dict(algorithm_sha256=filehash(__file__), source_sha256=filehash(common.A_INPUT),
                   scope_sha256=digest(scope), helper_sha256=filehash(common.__file__), method=METHOD,
                   model=common.MODEL, thinking_budget=common.THINKING_BUDGET, max_tokens=common.MAX_TOKENS)
    freeze(root / "inference_config.json", binding)
    pending = {}
    for did in ids[:size]:
        path = root / "predictions" / f"{did}.json"
        bind = digest([binding, items[did]])
        if path.is_file():
            checkpoint = read(path)
            if checkpoint["binding"] != bind or checkpoint["result_hash"] != digest(checkpoint["prediction"]):
                raise ValueError(f"Invalid inference checkpoint for {did}")
        else:
            pending[did] = path, bind
    if not pending:
        print(f"Verified {size}/{size} inference checkpoints", flush=True)
        return

    key = os.environ.get("QWEN_API_KEY") or os.environ.get("DASHSCOPE_API_KEY")
    client = Client(key, run_id)

    def process(did):
        path, bind = pending[did]
        prediction, trace = pipeline(client, items[did])
        save(path, dict(binding=bind, result_hash=digest(prediction), prediction=prediction, trace=trace))
        return len(prediction["claims"])

    failures = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        tasks = {pool.submit(process, did): did for did in pending}
        for i, task in enumerate(as_completed(tasks), size - len(pending) + 1):
            did = tasks[task]
            if task.cancelled():
                failures.append(did)
                continue
            try:
                count = task.result()
            except Exception as exc:
                failures.append(did)
                print(f"{i}/{size} {did} FAILED: {type(exc).__name__}: {exc}", flush=True)
                if client.stop.is_set():
                    for other in tasks:
                        other.cancel()
            else:
                print(f"{i}/{size} {did}: {count} predictions", flush=True)
    if failures:
        raise RuntimeError(f"Incomplete inference: {len(failures)} dialogues")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", default=METHOD)
    parser.add_argument("--size", type=int, choices=(50, 100), default=50)
    parser.add_argument("--workers", type=int, default=12)
    args = parser.parse_args()
    infer(args.run_id, args.size, args.workers)

