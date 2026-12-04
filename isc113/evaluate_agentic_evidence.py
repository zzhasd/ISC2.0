"""Append prediction-only scoring against the read-only ISC113 v3 snapshot."""

import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
import os
from copy import deepcopy
import csv
import json
import random
import re
import subprocess
import sys
import time
import unicodedata
from zipfile import ZIP_DEFLATED, ZipFile

from .AgenticEvidence import A_INPUT, METHOD
from .common import BASE, digest, filehash, freeze, read, run_folder, save
from .reference_pool.audit import a_index, map_index, stage, verify
from .reference_pool.backend import ReviewConnectionError, ReviewSession, UsageLimitError
from .reference_pool.inputs import WORK, identify, locate, normalized
from .reference_pool.rubric import A_PROMPT, A_SCHEMA, MAP_PROMPT, MAP_SCHEMA, PROTOCOL
from .reference_pool.score import score_dialogue


SCORING = BASE / "reference_pool"
PUBLISHED = SCORING / "scoring_output" / "ISC113_100dialogue_adjusted"
EXPECTED = (21498, 449, {"E1": 72, "E2": 455, "E3": 670}, 1029.5)
PRIMARY = {"adjusted_net_score": ("adjusted_net_points", "graded_total"),
           "weighted_atomic_recall": ("graded_hit", "graded_total")}
GATE = {"adjusted_net_score": .05, "weighted_atomic_recall": .05,
        "R_full": .03, "Slot_Coverage": .03}
GATE_QUALITY = ("mean_net_score", "P_raw", "Useful_Yield", "citation_sufficiency_rate")


def csv_rows(path):
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def published(kind):
    ext = "json" if kind == "summary" else "csv"
    return PUBLISHED.with_name(f"{PUBLISHED.name}_{kind}.{ext}")


def frozen_paths(did):
    return f"packets/{did}.json", f"adjudication/{did}/complete.json"


def load_frozen(did, snapshot):
    names = frozen_paths(did)
    for name in names:
        verify(filehash(WORK / name) == snapshot["sha256"][name], f"Frozen file changed: {name}")
    packet, sealed = (read(WORK / name) for name in names)
    verify(digest(packet) == snapshot["packet_digests"][did], f"Packet content checksum failed: {did}")
    verify(sealed["binding"] == digest([PROTOCOL, snapshot["packet_digests"][did]]),
           f"Audited packet binding failed: {did}")
    verify(sealed["result"]["id"] == did and digest(sealed["result"]) == sealed["result_hash"],
           f"Audited result checksum failed: {did}")
    return packet, sealed


def write_json(archive, name, value):
    archive.writestr(name, json.dumps(value, ensure_ascii=False, allow_nan=False))


def recalculate(archive, output, previous_counts=None):
    command = [sys.executable, "-B", str(SCORING / "recalculate.py"), str(archive), "--out", str(output)]
    if previous_counts is not None:
        command += ["--previous-counts", str(previous_counts)]
    completed = subprocess.run(command, cwd=BASE.parent, text=True, encoding="utf-8",
                               env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    output.mkdir(parents=True, exist_ok=True)
    (output / "recalculate.log").write_text(completed.stdout, encoding="utf-8")
    if completed.returncode:
        raise RuntimeError(f"recalculate.py failed for {archive}: {completed.stdout[-2000:]}")


def write_baselines(root, manifest, snapshot, ids, size):
    path = root / f"baseline-{size}.zip"
    temporary = path.with_suffix(".tmp")
    with ZipFile(temporary, "w", ZIP_DEFLATED) as archive:
        write_json(archive, "manifest.json", manifest)
        for did in ids[:size]:
            packet, sealed = load_frozen(did, snapshot)
            packet_name, result_name = frozen_paths(did)
            write_json(archive, packet_name, packet)
            write_json(archive, result_name, sealed)
    temporary.replace(path)
    output = root / f"baseline-{size}"
    recalculate(path, output, previous_counts=published("counts") if size == 100 else None)
    summary = read(output / f"ISC113_{size}dialogue_adjusted_summary.json")
    if size == 100:
        observed = (summary["raw_predictions"], summary["reference_facts"],
                    summary["reference_atoms"], summary["reference_max_points"])
        verify(observed == EXPECTED, "100-dialogue published denominator did not reproduce")
    print(f"Verified {size} dialogues: {summary}", flush=True)


def prepare(root):
    summary = read(published("summary"))
    ids = list(dict.fromkeys(row["dialogue_id"] for row in csv_rows(published("counts"))))
    verify(len(ids) == summary["completed"] == 100 and ids == sorted(ids),
           "Published snapshot order/count mismatch")
    manifest = read(WORK / "manifest.json")
    verify(set(ids) <= manifest["packets"].keys() and len(manifest["configs"]) == 50,
           "Published snapshot and manifest disagree")
    verify(read(WORK / "protocol.json") == PROTOCOL, "Review settings differ from the frozen protocol")
    verify(filehash(A_INPUT) == manifest["sources"]["inputs/dailydialog.json"],
           "The A-only inference input differs from the manifest")
    paths = ["manifest.json", "protocol.json", *(name for did in ids for name in frozen_paths(did))]
    snapshot = {
        "sha256": {name: filehash(WORK / name) for name in paths},
        "packet_digests": {did: manifest["packets"][did] for did in ids},
        "published_files": {kind: filehash(published(kind)) for kind in ("counts", "metrics", "summary")},
        "a_only_input_sha256": filehash(A_INPUT),
        "dialogue_order": "first occurrence in published counts (lexicographic dialogue ID)",
        "validation_size": 50,
        "expansion_gate_pp": {metric: 100 * margin for metric, margin in GATE.items()},
        "quality_gate": "No loss versus the adjusted-net baseline leader on mean net, strict precision, useful yield or citation sufficiency; no higher contradiction rate.",
        "primary_gate": "Require a positive paired bootstrap lower bound against the strongest baseline for each primary metric.",
    }
    for did in ids:
        load_frozen(did, snapshot)
    freeze(root / "frozen_snapshot.json", snapshot)
    freeze(root / "scope.json", {"dialogue_ids": ids})
    for size in (50, 100):
        write_baselines(root, manifest, snapshot, ids, size)


def formatting_key(text):
    # Guard token boundaries and meaning-bearing punctuation (e.g. re-sign,
    # 1.5, a question mark). Ignore spacing, final sentence periods and
    # typographic apostrophe forms only.
    text = normalized(text).translate(str.maketrans({"’": "'", "‘": "'"}))
    tokens = tuple(re.findall(r"\w+|[^\w\s]", text, re.UNICODE))
    stripped = "".join(ch for ch in text if not ch.isspace() and not unicodedata.category(ch).startswith("P"))
    return stripped, tokens


def ruling_signature(review, alias):
    signature = []
    for aid in review["claim_atoms"][alias]:
        atom, decision = review["atoms"][aid], review["decisions"][aid]
        signature.append((formatting_key(atom["text"]), atom["level"], atom["hedged"],
                          decision["status"], decision["target"], decision["match"], decision["contradiction"]))
    return sorted(signature)


def atom_key(atom):
    return normalized(atom["text"]), atom["level"], atom["hedged"]


def locked_atom_index(review):
    """Use a frozen atom only where exact canonical atom reviews agree."""
    groups = defaultdict(list)
    for aid, atom in review["atoms"].items():
        groups[atom_key(atom)].append(aid)
    index = {}
    for key, aids in groups.items():
        signatures = {
            tuple(review["decisions"][aid][field] for field in ("status", "target", "match", "contradiction"))
            for aid in aids
        }
        if len(signatures) == 1:
            index[key] = aids[0]
    return index


def location_key(rows):
    if not rows or any(row["status"] != "exact" for row in rows):
        return None
    return tuple(sorted((s["turn_id"], s["quote"], tuple(map(tuple, s["offsets"]))) for s in rows))


def select_cached_candidate(text, by_text, review):
    matches = by_text[formatting_key(text)]
    exact = [row for row in matches if normalized(row["text"]) == normalized(text)]
    eligible = exact or matches
    if not eligible:
        return None
    aliases = [review["candidate_ids"][row["id"]] for row in eligible]
    if any(ruling_signature(review, alias) != ruling_signature(review, aliases[0]) for alias in aliases[1:]):
        return None
    return eligible[0]


def add_predictions(original, sealed, prediction, directory, command, reviewer_factory=ReviewSession, *,
                    cache_result=None):
    """Reuse only checked equivalences. Fresh candidates never enter the reference pool."""
    packet = deepcopy(original)
    review = deepcopy(sealed["result"] if cache_result is None else cache_result["review"])
    if cache_result is not None:
        packet["a"] = deepcopy(cache_result["packet"]["a"])
    method = prediction.get("method", METHOD)
    did = packet["id"]
    a_turns = packet["a"]["turns"]
    a_lookup = {r["turn_id"]: r["text"] for r in a_turns}
    full_turns = packet["b"]["turns"]
    full_lookup = {r["turn_id"]: r["text"] for r in full_turns}
    fields = {f["id"]: f for fact in review["facts"] for f in fact["fields"]}
    cache = defaultdict(list)
    cached_quotes = defaultdict(list)
    for row in packet["a"]["candidates"]:
        cache[formatting_key(row["text"])].append(row)
    for row in packet["a"]["citations"]:
        key = location_key(row["located"])
        if key is not None:
            cached_quotes[row["candidate_id"], key].append(review["cite_ids"][row["id"]])

    counts = dict(claims=0, reused_claims=0, reused_citations=0, fresh_mappings=0,
                  previous_agent_claims=0, reused_atom_mappings=0)
    fresh, pending, pending_cites = {}, {}, []
    for i, claim in enumerate(prediction["claims"], 1):
        text = claim["claim"]
        certainty = claim["certainty"]
        submitted = claim["evidence"]
        located = [locate(a_lookup, span) for span in submitted]
        key = location_key(located)
        verify(key is not None and certainty in ("asserted", "qualified"), f"Invalid prediction: {did}/{i}")
        counts["claims"] += 1
        cached = select_cached_candidate(text, cache, review)
        if cached:
            cid = cached["id"]
            alias = review["candidate_ids"][cid]
            counts["reused_claims"] += 1
            counts["previous_agent_claims"] += cid not in sealed["result"]["candidate_ids"]
        else:
            cid = identify("new-c", [method, did, i, text])
            alias = f"c{len(review['candidate_ids']) + 1}"
            review["candidate_ids"][cid] = alias
            packet["a"]["candidates"].append(dict(id=cid, text=text, certainty=[certainty]))
            fresh[alias] = text
            pending[alias] = text

        orig_qid = identify("new-q", [method, did, i, submitted])
        qid = f"q{len(review['cite_ids']) + 1}"
        review["cite_ids"][orig_qid] = qid
        packet["a"]["citations"].append(dict(id=orig_qid, candidate_id=cid, certainty=[certainty],
                                            submitted=submitted, located=located))
        matches = [review["citations"][q] for q in cached_quotes[cid, key]]
        supports = {row["support"] for row in matches if row["structure"] == "valid"}
        if len(supports) == 1 and all(row["structure"] == "valid" for row in matches):
            review["citations"][qid] = dict(matches[0], located=located)
            counts["reused_citations"] += 1
        else:
            pending[alias] = text
            quotes = [{"turn_id": span["turn_id"], "quote": span["quote"]} for span in located]
            pending_cites.append(dict(id=qid, candidate_id=alias, quotes=quotes))
        packet["private"]["raw"].append(dict(
            id=identify("new-p", [method, did, i]), configuration=method, algorithm=method, family=method,
            dialogue_id=did, export="agentic-inference-checkpoint", index=i - 1, claim=text,
            certainty=certainty, candidate_id=cid, citation_id=orig_qid))

    if not pending:
        return packet, review, counts
    annotated = [{"id": alias, "text": text} for alias, text in pending.items()]
    exact_spans = {review["cite_ids"][row["id"]]: row["located"] for row in packet["a"]["citations"]}
    with reviewer_factory(command) as reviewer:
        a_payload = {"visible_A": a_turns, "candidates": annotated, "citation_bundles": pending_cites,
                     "similar_pairs": [], "disputed_A_judgments_to_recheck": []}
        claims, citations = stage(directory, "A00", A_PROMPT, a_payload, A_SCHEMA,
                                  lambda output: a_index(output, annotated, pending_cites, a_lookup), reviewer)
        for qid, ruling in citations.items():
            review["citations"][qid] = dict(support=ruling["support"], valid_spans_support=ruling["support"],
                                            structure="valid", reason=ruling["reason"], located=exact_spans[qid])
        new_atoms, atom_keys = {}, {}
        locked = locked_atom_index(review)
        for alias in fresh:
            review["claims"][alias] = claims[alias]
            review["claim_atoms"][alias] = []
            for atom in claims[alias]["atoms"]:
                key = atom_key(atom)
                if key in locked:
                    review["claim_atoms"][alias].append(locked[key])
                    counts["reused_atom_mappings"] += 1
                    continue
                aid = atom_keys.get(key)
                if aid is None:
                    aid = f"a{len(review['atoms']) + len(new_atoms) + 1}"
                    atom_keys[key] = aid
                    new_atoms[aid] = dict(atom, id=aid, from_candidates=[alias])
                else:
                    previous = new_atoms[aid]
                    previous["from_candidates"].append(alias)
                    if len(atom["evidence"]) < len(previous["evidence"]):
                        previous.update(evidence=atom["evidence"], reason=atom["reason"])
                review["claim_atoms"][alias].append(aid)
        if new_atoms:
            map_payload = {"complete_true_dialogue": full_turns, "fixed_pool_fields": list(fields.values()),
                           "requested_atoms": list(new_atoms.values()), "original_wording": fresh,
                           "disputed_mappings_to_recheck": []}
            decisions = stage(directory, "M00", MAP_PROMPT, map_payload, MAP_SCHEMA,
                              lambda output: map_index(output, new_atoms, fields, full_lookup), reviewer)
            review["atoms"].update(new_atoms)
            review["decisions"].update(decisions)
            counts["fresh_mappings"] = len(new_atoms)
    return packet, review, counts


def verify_scoring(packet, sealed, augmented, review, configs, method=METHOD):
    baseline = sealed["result"]
    verify(augmented["private"]["raw"][:len(packet["private"]["raw"])] == packet["private"]["raw"],
           "Original raw predictions changed")
    verify(review["facts"] == baseline["facts"], "Frozen pool facts changed")
    for k in ("claims", "claim_atoms", "atoms", "decisions", "candidate_ids", "cite_ids", "citations"):
        verify(all(review[k].get(rid) == row for rid, row in baseline[k].items()), f"Original {k} changed")
    augmented_configs = dict(configs, **{method: {"algorithm": method, "family": method}})
    _, before, old_counts = score_dialogue(packet, baseline, configs)
    _, after, counts = score_dialogue(augmented, review, augmented_configs)
    verify(before == after[:len(before)], "Baseline prediction scores changed")
    verify([row["counts"] for row in old_counts] == [row["counts"] for row in counts[:-1]],
           "Baseline counts changed")
    return counts[-1]["counts"]


def verify_snapshot(snapshot):
    for name, sha in snapshot["sha256"].items():
        verify(filehash(WORK / name) == sha, f"Frozen input changed: {name}")
    for kind, sha in snapshot["published_files"].items():
        verify(filehash(published(kind)) == sha, f"Published baseline changed: {kind}")


def previous_review(did, snapshot, packet, sealed, configs, prior_root):
    if prior_root is None:
        return None
    path = prior_root / "review" / did / "complete.json"
    if not path.exists():
        return None
    previous = read(path)
    result = previous["result"]
    old_prediction = read(prior_root / "predictions" / f"{did}.json")["prediction"]
    old_implementation = read(prior_root / "review_implementation.json")
    verify(old_implementation["protocol"] == PROTOCOL, "Previous judge used a different protocol")
    old_binding = digest([snapshot["packet_digests"][did], sealed["result_hash"], old_prediction,
                          old_implementation["sha256"], PROTOCOL])
    reuse_binding = previous["binding_parts"] if "binding_parts" in previous else []
    verify(previous["binding"] in (old_binding, digest([snapshot["packet_digests"][did], sealed["result_hash"],
           old_prediction, old_implementation["sha256"], PROTOCOL, *reuse_binding])),
           f"Previous review is inconsistent with the frozen pool: {did}")
    verify(previous["result_hash"] == digest(result), f"Previous review result hash mismatch: {did}")
    old_config = old_prediction["method"]
    verify_scoring(packet, sealed, result["packet"], result["review"], configs, old_config)
    return result


def judge_one(did, root, snapshot, configs, prediction, command, prior_root):
    packet, sealed = load_frozen(did, snapshot)
    cache = previous_review(did, snapshot, packet, sealed, configs, prior_root)
    binding_parts = [digest(cache)]
    binding = digest([snapshot["packet_digests"][did], sealed["result_hash"], prediction,
                      filehash(__file__), PROTOCOL, *binding_parts])
    folder = root / "review" / did
    path = folder / "complete.json"
    if path.exists():
        checkpoint = read(path)
        verify(checkpoint["binding"] == binding and checkpoint["result_hash"] == digest(checkpoint["result"]),
               f"New review checkpoint checksum mismatch: {did}")
        result = checkpoint["result"]
        return result["reuse"]
    for attempt in range(2):
        try:
            new_packet, review, counts = add_predictions(packet, sealed, prediction, folder, command, cache_result=cache)
            break
        except ReviewConnectionError:
            if attempt:
                raise
            time.sleep(15)
    stats = verify_scoring(packet, sealed, new_packet, review, configs, prediction["method"])
    result = {"packet": new_packet, "review": review, "reuse": counts, "scores": stats}
    save(path, {"binding": binding, "binding_parts": binding_parts, "result_hash": digest(result), "result": result})
    return counts


def paired_deltas(counts, best, ids, method):
    lookup = {(r["configuration"], r["dialogue_id"]): r for r in counts}
    paired = {}
    for metric, (num, den) in PRIMARY.items():
        base = best[metric]["configuration"]
        vector = [tuple(float(lookup[c, did][k]) for c in (method, base) for k in (num, den)) for did in ids]
        rng = random.Random(20261201)
        values = []
        for _ in range(2000):
            pairs = rng.choices(vector, k=len(vector))
            a, ad, b, bd = map(sum, zip(*pairs))
            if ad and bd:
                values.append(a / ad - b / bd)
        values.sort()
        if values:
            paired[metric] = [values[int((len(values) - 1) * p)] for p in (.025, .975)]
        else:
            paired[metric] = [None, None]
    return paired


def compare(root, size, ids, method):
    stem = f"ISC113_{size}dialogue_adjusted"
    output = root / f"scoring-{size}"
    rows = csv_rows(output / f"{stem}_metrics.csv")
    new = next(row for row in rows if row["configuration"] == method)
    baseline = [row for row in rows if row["configuration"] != method]
    metrics = (*GATE, *GATE_QUALITY, "contradiction_rate", "E1_weighted_recall",
               "E2_weighted_recall", "E3_weighted_recall", "E1_Recall", "E2_Recall",
               "dedup_positive_points", "dedup_conflict_penalty")
    lower_is_better = {"contradiction_rate", "dedup_conflict_penalty"}
    best = {}
    comparison = {}
    for metric in metrics:
        candidates = [r for r in baseline if r[metric]]
        best[metric] = (min if metric in lower_is_better else max)(candidates, key=lambda r: float(r[metric]))
        comparison[metric] = {
            "new": float(new[metric]) if new[metric] else None,
            "strongest_baseline": float(best[metric][metric]),
            "baseline_configuration": best[metric]["configuration"],
        }
    lead = best["adjusted_net_score"]
    paired = paired_deltas(csv_rows(output / f"{stem}_counts.csv"), best, ids, method)
    gate_checks = {}
    for metric, margin in GATE.items():
        row = comparison[metric]
        gate_checks[metric] = row["new"] is not None and row["new"] - row["strongest_baseline"] >= margin
    for metric in GATE_QUALITY:
        row = comparison[metric]
        gate_checks[metric] = row["new"] is not None and row["new"] >= float(lead[metric])
    gate_checks["contradiction_rate"] = comparison["contradiction_rate"]["new"] is not None and (
        comparison["contradiction_rate"]["new"] <= float(lead["contradiction_rate"]))
    for metric, interval in paired.items():
        gate_checks[metric + "_paired_ci"] = interval[0] is not None and interval[0] > 0
    result = {"dialogues": size, "expansion_gate_passed": all(gate_checks.values()), "gate_checks": gate_checks,
              "rank": int(new["rank"]), "raw_predictions": int(float(new["raw_predictions"])),
              "reference_max_points": float(new["reference_max_points"]), "metrics": comparison,
              "adjusted_net_baseline_leader": {k: lead[k] for k in ("configuration", *metrics)},
              "paired_95_intervals_against_metric_leaders": paired}
    save(output / "comparison.json", result)
    print(json.dumps(result, ensure_ascii=False, indent=2), flush=True)


def evaluate(root, size, command, workers, wait, prior_root=None):
    verify(1 <= workers <= 3, "The frozen review uses at most three workers")
    snapshot = read(root / "frozen_snapshot.json")
    verify_snapshot(snapshot)
    scope = read(root / "scope.json")
    ids = scope["dialogue_ids"][:size]
    if size == 100:
        verify(read(root / "scoring-50" / "comparison.json")["expansion_gate_passed"],
               "The 50-dialogue expansion gate has not passed")
    binding = read(root / "inference_config.json")
    method = binding["method"]
    if prior_root is not None:
        verify(read(prior_root / "frozen_snapshot.json") == snapshot, "Previous review used another snapshot")
        verify(read(prior_root / "inference_config.json")["method"] != method, "Review reuse needs a distinct prior configuration")
    verify(method not in read(WORK / "manifest.json")["configs"], "New configuration collides with a frozen baseline")
    verify(filehash(A_INPUT) == snapshot["a_only_input_sha256"], "A-only inference source changed")
    verify(binding["scope_sha256"] == digest(scope) and binding["source_sha256"] == snapshot["a_only_input_sha256"],
           "Prediction scope does not match the frozen snapshot")
    items = {item["dialogue_id"]: item for item in read(A_INPUT)}
    manifest = read(WORK / "manifest.json")
    predictions = {}
    for did in ids:
        checkpoint = read(root / "predictions" / f"{did}.json")
        prediction = checkpoint["prediction"]
        verify(prediction["dialogue_id"] == did and prediction["method"] == method
               and checkpoint["binding"] == digest([binding, items[did]])
               and checkpoint["result_hash"] == digest(prediction), f"Invalid prediction checkpoint: {did}")
        predictions[did] = prediction

    from .reference_pool.__main__ import audit_lock, wait_for_quota
    with audit_lock(root):
        freeze(root / "review_implementation.json", {"sha256": filehash(__file__), "protocol": PROTOCOL})
        pending = list(ids)
        finished = {}
        while pending:
            errors = {}
            quota = False
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = {pool.submit(judge_one, did, root, snapshot, manifest["configs"], predictions[did], command, prior_root): did
                           for did in pending}
                for future in as_completed(futures):
                    did = futures[future]
                    if future.cancelled():
                        continue
                    try:
                        finished[did] = future.result()
                    except UsageLimitError as error:
                        quota = True
                        print(f"Review quota: {did} {error}", flush=True)
                        for other in futures:
                            other.cancel()
                    except Exception as error:
                        errors[did] = f"{type(error).__name__}: {error}"
                        print(f"Review failed: {did} {errors[did]}", flush=True)
                    else:
                        print(f"Reviewed {len(finished)}/{size} {did}: {finished[did]}", flush=True)
            pending = [did for did in ids if did not in finished]
            save(root / f"review_status_{size}.json",
                 {"completed": sorted(finished), "pending": pending, "failures": errors, "quota_limited": quota})
            if errors:
                raise RuntimeError(f"{len(errors)} review errors, see {root / f'review_status_{size}.json'}")
            if quota and pending:
                if not wait:
                    raise RuntimeError("Codex review quota reached; rerun to resume")
                wait_for_quota(root, command)

        manifest["configs"][method] = {"algorithm": method, "family": method}
        manifest["inventory"]["configurations"] += 1
        manifest["inventory"]["algorithms"] += 1
        archive_path = root / f"scoring-{size}.zip"
        temporary = archive_path.with_suffix(".tmp")
        with ZipFile(temporary, "w", ZIP_DEFLATED) as archive:
            write_json(archive, "manifest.json", manifest)
            for did in ids:
                record = read(root / "review" / did / "complete.json")["result"]
                packet_name, result_name = frozen_paths(did)
                write_json(archive, packet_name, record["packet"])
                write_json(archive, result_name, {"result": record["review"]})
        temporary.replace(archive_path)
        output = root / f"scoring-{size}"
        previous = root / f"baseline-{size}" / f"ISC113_{size}dialogue_adjusted_counts.csv"
        recalculate(archive_path, output, previous_counts=previous)
        verify_snapshot(snapshot)
        save(output / "review_reuse.json", {
            "totals": {k: sum(r[k] for r in finished.values()) for k in next(iter(finished.values()))},
            "per_dialogue": finished,
            "review_model": PROTOCOL["model"], "reasoning_effort": PROTOCOL["effort"],
        })
        compare(root, size, ids, method)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", default=METHOD)
    parser.add_argument("--size", type=int, choices=(50, 100), default=50)
    parser.add_argument("--codex", default="codex")
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--wait-for-quota", action="store_true")
    parser.add_argument("--reuse-review-from", help="An earlier configuration judged against the same pool")
    parser.add_argument("phase", choices=("prepare", "evaluate"))
    args = parser.parse_args()
    root = run_folder(args.run_id)
    if args.phase == "prepare":
        prepare(root)
    else:
        evaluate(root, args.size, args.codex, args.workers, args.wait_for_quota,
                 run_folder(args.reuse_review_from) if args.reuse_review_from else None)


if __name__ == "__main__":
    main()

