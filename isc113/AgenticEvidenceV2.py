"""Agentic ISC113 extraction with event-field expansion and a separate quote-only critic.

This module reads only ISC113 A-side inputs and optional A-only seed checkpoints.
It never loads evaluation results. Each agent uses the historical per-request
Qwen Flash configuration. The trace identifies which agent proposed each claim.
"""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os

from . import AgenticEvidence as seed
from .client import Client
from .common import digest, filehash, freeze, read, run_folder, save, validate_input


METHOD = "agentic_evidence_ledger_v2"

FIELDS = seed.RULES + """
Use event roles to recover additional, independently checkable B facts.
Build a scratch ledger in chronological order. Treat every clause as a
potential anchor, regardless of whether that A turn already supports a claim.
For each event or state name the B-centered core and examine these distinct
facets: participant and direction, exact object or recipient, place or channel,
before/after state, time, amount, constraints, status, and concrete purpose.
Use explicit content within a side clause as well as the main clause. If a
facet states a substantive field in its own right, give it a standalone B
claim which identifies the event. Preserve all arguments needed to tell
apart distinct events. Skip facets whose independence would amount to a
generalization or paraphrase. Do not guess any unspoken value for a slot.
Prior output is intentionally withheld. Search A with fresh eyes.
""" + seed.CLAIM_FORMAT

CONTRASTS = seed.RULES + """
Recover overlooked pragmatic facts for which an exact A clause supplies a
substantive clue. Compare a plausible world where B has the particular
attribute to a plausible world where B does not. Write an attribute only
when you can quote the word, reference, meaningful follow-up, or combination
of turns that distinguishes those worlds. Log generic greetings, topic
shifts or open questions as no evidence when they do not distinguish them.
Pay special attention to these overlooked facets:
- The named or otherwise identifiable object of a concrete B inquiry.
- What B may have just expressed, done, sought or agreed to, separate from
  the act A subsequently offers or performs.
- What an A correction, confirmation, apology, refusal, or thank-you
  specifically says about B's role, action, idea, or surprise.
- Established cross-turn details of a request or intention, including
  purpose, action direction, status, and the relation to another person.
- Acknowledged prior events and their separately licensed conditions.
Avoid both sides of unresolved alternatives. Include the conserved B fact
if the specific qualifier is ambiguous, and emit a weak hypothesis only
if evidence independently favors its content. Audit every logical relation
before keying it to a quote. Do not restate A-only details as facts about B.
""" + seed.CLAIM_FORMAT

QUOTE_CRITIC = seed.RULES + """
Independently test each proposed claim using ONLY the submitted quotes
shown with it. Complete dialogue and generator reasoning are withheld.
Focus on the weakest material claim field. Can the quote license a
different speaker, event status, direction, polarity, quantity, scope or
conditional meaning? Quote-level semantic relevance is required.
Use supported when these quotes favor the specific claim at the stated
strength (including the weaker standard for a qualified hypothesis).
Use bridge when a concrete omitted bit of A context could license the
claim, and say precisely which bridging premise is needed. Use conflict
for a specific mismatch or adverse inference in the actual words, and
identify the field. A quote mentioning a related topic is insufficient.
Give one ruling per ID. Return only
{"checks":[{"id":"c1","verdict":"supported|bridge|conflict","reason":"short reason"}]}.
"""

PROOF_REVIEW = seed.RULES + """
Resolve each candidate against every original A turn. Verify independently
before using the quote critic's note. The critic sees only snippets and can
miss a bridge or misread a referent. The proposals and critic are fallible.
Apply two distinct goals:
1. Preserve substantial B facts with a concrete witness. Cover independently
   meaningful event facets when warranted. An event, B's role in that event,
   and a distinct specific material facet can each be informative. Remove
   generalizations and paraphrases that add no independent content.
2. Reject false details before they enter the output. Ask whether A's literal
   words all remain natural if the subject, action direction, status,
   polarity, numeric detail or any important argument is different. A question
   to B does not establish B's answer or prove B first asked about the same
   thing. Addressing B by a social title, proposing an action, and A's own
   statement of a goal do not license an unqualified claim about B's identity,
   completed action or intent. When the intended event is not uniquely determined, retain the strongest
   genuine shared B proposition. Use a qualified, specific hypothesis only
   if the exact quoted clues favor it over a credible alternative. A hedge
   does not rescue a wrong subject, a false detail, or a generic possibility.

For proposals labeled bridge, locate the missing premise in A and add its
exact span, or narrow the proposition to what the submitted evidence
licenses. For conflict, repair only when an exact A span corrects the
specific defect and still supports the resulting meaningful proposition.
Reject unsupported assertions, incompatible alternatives and A-only
observations. Deduplicate only equivalent messages. Keep independently
informative fields even if they share a turn or cite the same event.
Return each ID exactly once. Keep the exact wording on accept.
Return only {"decisions":[{"id":"c1","action":"accept|repair|drop",
"reason":"short verdict","result":null}],"missing":[]}. For accept or repair
result is the claim object below. Use null on drop. Leave missing empty.
Claim object: {"claim":"B ...","level":"E1|E2|E3","evidence":[{"turn_id":1,
"quote":"verbatim substring"}],"basis":"short source argument",
"alternative":"competing interpretation for E3, otherwise empty"}.
"""


def load_seed(root, item, binding):
    did = item["dialogue_id"]
    path = root / "predictions" / f"{did}.json"
    if not path.is_file():
        return None
    row = read(path)
    pred = row["prediction"]
    if (row["binding"] != digest([binding, item]) or row["result_hash"] != digest(pred)
            or pred["dialogue_id"] != did or pred["method"] != seed.METHOD):
        raise ValueError(f"A-only seed checkpoint mismatch for {did}")
    return row["trace"]


def read_critique(output, candidates):
    if not isinstance(output, dict) or not isinstance(output.get("checks"), list):
        raise ValueError("Expected quote checks")
    checks = {}
    for row in output["checks"]:
        if not isinstance(row, dict):
            raise ValueError("Invalid quote check")
        cid = row.get("id")
        verdict, reason = row.get("verdict"), row.get("reason")
        if (not isinstance(cid, str) or cid not in candidates or cid in checks
                or verdict not in ("supported", "bridge", "conflict")
                or not isinstance(reason, str) or not reason.strip()):
            raise ValueError("Invalid quote check ID, verdict or reason")
        checks[cid] = {"verdict": verdict, "reason": reason}
    if set(checks) != candidates.keys():
        raise ValueError("Missing quote checks")
    return checks


def group_for_review(candidates):
    """Keep claims with related evidence in the same review batch."""
    def position(row):
        turns = tuple(sorted({span["turn_id"] for span in row["evidence"]}))
        return turns, row["claim"]

    ordered = sorted(candidates, key=lambda cid: position(candidates[cid]))
    return [{cid: candidates[cid] for cid in ordered[i:i + 9]} for i in range(0, len(ordered), 9)]


def pipeline(client, item, trace=None):
    validate_input(item)
    did, visible = item["dialogue_id"], item["visible_turns"]
    by_turn = {r["turn_id"]: r["text"] for r in visible}
    if trace is None:
        _, trace = seed.pipeline(client, item)

    final_seed = [d["result"] for d in trace["decisions"] if d["result"] is not None] + trace["missing"]
    prior = {d["id"]: d for d in trace["decisions"]}
    proposals = {}
    task_ids, pass_counts = {}, Counter()

    def call(name, prompt, data, validate):
        request = seed.payload(prompt, data)
        request["messages"][1]["content"] = json.dumps(data, ensure_ascii=False, sort_keys=True)
        logical = f"{did}:v2:{name}"
        try:
            response, task_ids[name] = client.call(logical, request, validate)
        except RuntimeError as exc:
            if str(exc) != f"Attempt limit exceeded: {logical}":
                raise
            request["messages"][0]["content"] += (
                "\nYour prior response failed validation. Use exactly the requested JSON keys. "
                "Return every supplied ID once and copy evidence verbatim."
            )
            response, task_ids[name] = client.call(logical + ":format_retry", request, validate)
        return response

    def add(rows, route):
        pass_counts[route] += len(rows)
        for row in rows:
            key = seed.norm(row["claim"])
            if key in proposals:
                saved = proposals[key]
                if route not in saved["routes"]:
                    saved["routes"].append(route)
                for span in row["evidence"]:
                    if span not in saved["evidence"]:
                        saved["evidence"].append(span)
            else:
                proposals[key] = dict(row, routes=[route], evidence=list(row["evidence"]))

    add(final_seed, "seed_admitted")
    add([v for cid, v in trace["proposals"].items() if prior[cid]["action"] == "drop"],
        "seed_reconsidered")
    for route, prompt in (("event_fields", FIELDS), ("contrastive_entailment", CONTRASTS)):
        rows = call(route, prompt, {"visible_turns": visible}, lambda obj: seed.read_proposals(obj, by_turn))
        add(rows, route)

    candidates = {f"c{i}": row for i, row in enumerate(proposals.values(), 1)}
    final, critique, repair_checks, decisions = {}, {}, {}, []
    for i, batch in enumerate(group_for_review(candidates), 1):
        quote_view = [dict(id=cid, claim=row["claim"], evidence=row["evidence"]) for cid, row in batch.items()]
        checks = call(f"quote_critic_{i}", QUOTE_CRITIC, {"candidates": quote_view},
                      lambda obj: read_critique(obj, batch))
        critique.update(checks)
        full_view = [dict(row, quote_check=checks[row["id"]]) for row in quote_view]
        findings, _ = call(f"proof_review_{i}", PROOF_REVIEW, {"visible_turns": visible, "candidates": full_view},
                           lambda obj: seed.read_decisions(obj, batch, by_turn))
        decisions.extend(findings)
        to_retest = {
            outcome["id"]: outcome["result"] for outcome in findings
            if outcome["result"] is not None and
            (outcome["action"] == "repair" or checks[outcome["id"]]["verdict"] != "supported")
        }
        if to_retest:
            revised_view = [dict(id=cid, claim=row["claim"], evidence=row["evidence"])
                            for cid, row in to_retest.items()]
            confirmed = call(f"recheck_proof_{i}", QUOTE_CRITIC, {"candidates": revised_view},
                             lambda obj: read_critique(obj, to_retest))
            repair_checks.update(confirmed)
        for outcome in findings:
            cid, row = outcome["id"], outcome["result"]
            if row is None or (cid in repair_checks and repair_checks[cid]["verdict"] != "supported"):
                continue
            final.setdefault(seed.norm(row["claim"]), dict(row, candidate_id=cid))

    predictions = [
        {"claim": row["claim"], "attribute": "B attribute",
         "certainty": "qualified" if seed.HEDGE.search(row["claim"]) else "asserted",
         "evidence": row["evidence"]}
        for row in final.values()
    ]
    pred = {k: item[k] for k in ("item_id", "dialogue_id", "dataset", "direction")}
    pred.update(method=METHOD, claims=predictions)
    summary = {"tasks": task_ids, "seed_tasks": trace["tasks"], "pass_counts": dict(pass_counts),
               "proposals": candidates, "quote_critique": critique, "repair_checks": repair_checks,
               "decisions": decisions,
               "output_sources": {row["claim"]: candidates[row["candidate_id"]]["routes"] for row in final.values()},
               "levels": dict(Counter(row["level"] for row in final.values()))}
    return pred, summary


def infer(run_id, size, workers, seed_run):
    if not 1 <= workers <= 12:
        raise ValueError("Workers must be between 1 and 12")
    root, seed_root = run_folder(run_id), run_folder(seed_run)
    scope = read(root / "scope.json")
    input_hash = filehash(seed.A_INPUT)
    seed_binding = read(seed_root / "inference_config.json")
    if (set(scope) != {"dialogue_ids"} or len(scope["dialogue_ids"]) != 100
            or scope != read(seed_root / "scope.json") or seed_binding["scope_sha256"] != digest(scope)
            or seed_binding["source_sha256"] != input_hash or seed_binding["method"] != seed.METHOD
            or seed_binding["algorithm_sha256"] != filehash(seed.__file__)):
        raise ValueError("Invalid A-only input or seed scope")
    ids = scope["dialogue_ids"][:size]
    if len(set(ids)) != size:
        raise ValueError("Repeated dialogue IDs")
    items = {row["dialogue_id"]: validate_input(row) for row in read(seed.A_INPUT)}
    binding = {"algorithm_sha256": filehash(__file__), "source_sha256": input_hash,
               "scope_sha256": digest(scope), "method": METHOD, "model": seed.MODEL,
               "thinking_budget": seed.THINKING_BUDGET, "max_tokens": seed.MAX_TOKENS,
               "seed_run": seed_run, "seed_algorithm_sha256": filehash(seed.__file__),
               "seed_binding_sha256": digest(seed_binding)}
    freeze(root / "inference_config.json", binding)
    jobs = []
    for did in ids:
        path = root / "predictions" / f"{did}.json"
        identity = digest([binding, items[did]])
        if path.exists():
            checkpoint = read(path)
            if checkpoint["binding"] != identity or checkpoint["result_hash"] != digest(checkpoint["prediction"]):
                raise ValueError(f"Invalid prediction checkpoint: {did}")
        else:
            jobs.append((did, path, identity))
    if not jobs:
        print(f"Verified {size}/{size} V2 inference checkpoints", flush=True)
        return

    key = os.environ.get("QWEN_API_KEY") or os.environ.get("DASHSCOPE_API_KEY")
    client = Client(key, run_id)

    def process(job):
        did, path, identity = job
        item = items[did]
        trace = load_seed(seed_root, item, seed_binding)
        pred, diagnostic = pipeline(client, item, trace)
        save(path, {"binding": identity, "result_hash": digest(pred), "prediction": pred, "trace": diagnostic})
        return len(pred["claims"])

    failures = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(process, job): job[0] for job in jobs}
        for i, future in enumerate(as_completed(futures), size - len(jobs) + 1):
            did = futures[future]
            try:
                count = future.result()
            except Exception as exc:
                print(f"{did} FAILED: {type(exc).__name__}: {exc}", flush=True)
                failures.append(did)
                if client.stop.is_set():
                    for other in futures:
                        other.cancel()
            else:
                print(f"{i}/{size} {did}: {count} predictions", flush=True)
    if failures:
        raise RuntimeError(f"V2 inference incomplete: {len(failures)} dialogues failed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", default=METHOD)
    parser.add_argument("--seed-run", default="agentic_evidence_ledger_v1_repaired")
    parser.add_argument("--size", type=int, choices=(50, 100), default=50)
    parser.add_argument("--workers", type=int, default=12)
    args = parser.parse_args()
    infer(args.run_id, args.size, args.workers, args.seed_run)

