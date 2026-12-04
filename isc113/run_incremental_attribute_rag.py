"""Prepare and score the four-stage attribute experiment against the frozen v3 pool."""

import argparse
import csv
import json
from collections import Counter
from zipfile import ZipFile

from . import evaluate_agentic_evidence as review
from .client import Client
from .common import digest, filehash, freeze, read, run_folder, save
from .IncrementalAttributeRAG import (
    CONTRACT, METHOD, RUN_ID, SOURCE, STAGES, get_api_key, index_turns, infer, merge,
    prediction_binding, retrieve, validate_response,
)
from .reference_pool.__main__ import audit_lock
from .reference_pool.scoring_core import score_dialogue


SIZE = 50
ROOT = run_folder(RUN_ID)


class FormatRecoveryClient(Client):
    """Retry exhausted JSON-format failures with an explicit serialization reminder."""

    def call(self, name, payload, validate):
        try:
            return super().call(name, payload, validate)
        except RuntimeError as error:
            if str(error) != f"Attempt limit exceeded: {name}" or self.stop.is_set():
                raise
            task_id = digest({"logical_name": name, "payload": payload})
            attempts = [row for row in self.rows if row["task_id"] == task_id and row["event"] == "complete"]
            if not any(row.get("error", "").startswith("JSONDecodeError:") for row in attempts):
                raise
        messages = [dict(message) for message in payload["messages"]]
        messages[0]["content"] += (
            "\nOutput starts with { and ends with }. Do not add Markdown, a language tag, XML, "
            "explanations or any characters outside the JSON object. Use the same schema and research task."
        )
        return super().call(f"{name}/json_format_recovery", dict(payload, messages=messages), validate)


def prepare():
    published_counts = review.csv_rows(review.published("counts"))
    ids = list(dict.fromkeys(row["dialogue_id"] for row in published_counts))
    manifest = read(review.WORK / "manifest.json")
    review.verify(len(ids) == 100 and ids == sorted(ids) and len(manifest["configs"]) == 50
                  and manifest["inventory"]["algorithms"] == 43, "Published scope has changed")
    source_hash = filehash(SOURCE)
    review.verify(source_hash == manifest["sources"]["inputs/dailydialog.json"]
                  and read(review.WORK / "protocol.json") == review.PROTOCOL, "Input or scoring protocol changed")
    names = ["manifest.json", "protocol.json", *(n for d in ids for n in review.frozen_paths(d))]
    snapshot = {
        "sha256": {n: filehash(review.WORK / n) for n in names},
        "packet_digests": {d: manifest["packets"][d] for d in ids},
        "published_files": {k: filehash(review.published(k)) for k in ("counts", "metrics", "summary")},
        "a_only_input_sha256": source_hash,
        "dialogue_order": "first occurrence in published counts (lexicographic dialogue ID)",
    }
    items = {item["dialogue_id"]: item["visible_turns"] for item in read(SOURCE)}
    for did in ids[:SIZE]:
        packet, _ = review.load_frozen(did, snapshot)
        review.verify(packet["a"]["turns"] == items[did], f"A-only input mismatch: {did}")
    ROOT.mkdir(parents=True, exist_ok=True)
    with audit_lock(ROOT):
        freeze(ROOT / "scope.json", {"dialogue_ids": ids})
        freeze(ROOT / "frozen_snapshot.json", snapshot)
        review.write_baselines(ROOT, manifest, snapshot, ids, SIZE)
        verify_baselines(published_counts, ids[:SIZE])
        review.verify_snapshot(snapshot)


def verify_baselines(published, ids):
    path = ROOT / f"baseline-{SIZE}" / f"ISC113_{SIZE}dialogue_adjusted_counts.csv"
    selected = set(ids)
    source = {(r["configuration"], r["dialogue_id"]): r for r in published if r["dialogue_id"] in selected}
    replayed = {(r["configuration"], r["dialogue_id"]): r for r in review.csv_rows(path)}
    review.verify(len(source) == len(replayed) == 50 * SIZE and source.keys() == replayed.keys(),
                  "The replayed baseline configurations or dialogues differ")
    for key, expected in source.items():
        actual = replayed[key]
        for field in (expected.keys() & actual.keys()) - {"configuration", "dialogue_id"}:
            review.verify(abs(float(expected[field] or 0) - float(actual[field] or 0)) <= 1e-9,
                          f"Published baseline value mismatch: {key}/{field}")
    print(f"Matched {len(source)} baseline configuration-dialogue rows to the published counts.", flush=True)


def validate_predictions():
    scope = read(ROOT / "scope.json")
    config = read(ROOT / "inference_config.json")
    review.verify(config == prediction_binding(scope), "Prediction implementation or source changed")
    items = {item["dialogue_id"]: item for item in read(SOURCE)}
    summary = Counter()
    per_dialogue = {}
    for did in scope["dialogue_ids"][:SIZE]:
        item = items[did]
        checkpoint = read(ROOT / "predictions" / f"{did}.json")
        prediction = checkpoint["prediction"]
        review.verify(checkpoint["binding"] == digest([config, item])
                      and checkpoint["result_hash"] == digest(prediction)
                      and (prediction["item_id"], prediction["dialogue_id"], prediction["method"])
                      == (item["item_id"], did, METHOD), f"Incorrect prediction binding: {did}")
        trace = ROOT / "inference_traces" / did
        ledger = read(trace / "attribute_ledger.json")
        excerpts = index_turns(item["visible_turns"])
        expected = [{"claim": row["statement"].strip(), "certainty": row["certainty"],
                     "evidence": [{"turn_id": excerpts[eid].turn_id, "quote": excerpts[eid].text}
                                  for eid in row["evidence_ids"]],
                     "subjects": row["subjects"], "attribute_id": row["attribute_id"]}
                    for row in ledger if "B" in row["subjects"]]
        review.verify(prediction["claims"] == expected, f"Output does not match the B projection: {did}")

        stage_usage = {}
        additions = {}
        b_additions = {}
        replayed = []
        next_id = 1
        for ordinal, (name, task) in enumerate(STAGES, 1):
            entry = read(trace / f"{ordinal:02d}_{name}.json")
            retrieved = retrieve(excerpts, replayed, name)
            payload = {**retrieved, "prior_attributes": replayed}
            stage_binding = digest([checkpoint["binding"], CONTRACT + "\n\n" + task, payload])
            review.verify(entry["binding"] == stage_binding and entry["payload"] == payload
                          and entry["response_hash"] == digest(entry["response"]),
                          f"Stage data binding or A-only retrieval mismatch: {did}/{name}")
            visible_ids = {row["id"] for key in ("original_turns", "retrieved_turns", "underused_clauses")
                           for row in retrieved.get(key, [])}
            validate_response(entry["response"], visible_ids, {row["attribute_id"] for row in replayed}, name)
            replayed, next_id = merge(replayed, entry["response"], next_id)
            additions[name] = len(entry["response"]["additions"])
            b_additions[name] = sum("B" in row["subjects"] for row in entry["response"]["additions"])
            stage_usage[name] = entry["metadata"]["usage"] or {}
            summary.update(stage_usage[name])
        review.verify(replayed == ledger, f"Ledger cannot be reproduced from the four stages: {did}")
        summary.update(dialogues=1, attributes=len(ledger), claims=len(expected))
        per_dialogue[did] = {"attributes": len(ledger), "claims": len(expected),
                             "proposed_additions": additions, "proposed_B_additions": b_additions,
                             "usage": stage_usage}
    save(ROOT / "inference_summary.json", {"totals": summary, "by_dialogue": per_dialogue})
    print(f"Verified {summary['dialogues']} sealed predictions, {summary['claims']} B claims.", flush=True)


def write_ranked_comparison():
    folder = ROOT / f"scoring-{SIZE}"
    rows = review.csv_rows(folder / f"ISC113_{SIZE}dialogue_adjusted_metrics.csv")
    new = next(row for row in rows if row["configuration"] == METHOD)
    best = read(folder / "comparison.json")["metrics"]
    fields = ["metric", "new", "rank_among_51", "evaluated_configurations",
              "strongest_baseline", "baseline_configuration", "delta_favorable"]
    with (folder / "metric_ranks.csv").open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for metric, values in best.items():
            lower_is_better = metric in ("contradiction_rate", "dedup_conflict_penalty")
            sign = -1 if lower_is_better else 1
            estimates = [float(row[metric]) for row in rows if row[metric]]
            improved_by = None if not new[metric] else sign * (float(new[metric]) - values["strongest_baseline"])
            rank = None if not new[metric] else 1 + sum(sign * x > sign * float(new[metric]) for x in estimates)
            writer.writerow({"metric": metric, **values, "rank_among_51": rank,
                             "evaluated_configurations": len(estimates), "delta_favorable": improved_by})


def write_stage_contributions():
    """Re-score cumulative subsets of the sealed final ledger using its original rulings."""
    scope = read(ROOT / "scope.json")["dialogue_ids"][:SIZE]
    cumulative = {name: Counter() for name, _ in STAGES}
    archive_path = ROOT / f"scoring-{SIZE}.zip"
    with ZipFile(archive_path) as archive:
        for did in scope:
            trace = ROOT / "inference_traces" / did
            origins = {}
            ledger = []
            next_id = 1
            for rank, (name, _) in enumerate(STAGES, 1):
                path = trace / f"{rank:02d}_{name}.json"
                previous_id = next_id
                ledger, next_id = merge(ledger, read(path)["response"], next_id)
                origins.update({f"P{i}": rank for i in range(previous_id, next_id)})
            sealed = read(ROOT / "predictions" / f"{did}.json")["prediction"]
            ranks = [origins[claim["attribute_id"]] for claim in sealed["claims"]]
            packet_path, review_path = review.frozen_paths(did)
            packet = json.loads(archive.read(packet_path))
            ruling = json.loads(archive.read(review_path))["result"]
            raw = [row for row in packet["private"]["raw"] if row["configuration"] == METHOD]
            review.verify(len(raw) == len(ranks) and [x["claim"] for x in raw] ==
                          [x["claim"] for x in sealed["claims"]], f"Scored claim sequence changed: {did}")
            for rank, (name, _) in enumerate(STAGES, 1):
                packet["private"]["raw"] = [row for row, origin in zip(raw, ranks) if origin <= rank]
                _, graded, counts = score_dialogue(packet, ruling, {METHOD: {}})
                penalties = {}
                for claim in graded:
                    for atom in claim["atoms"]:
                        if atom["severity"]:
                            penalties[atom["id"]] = max(penalties.get(atom["id"], 0), atom["severity"])
                cumulative[name].update(counts[0]["counts"])
                cumulative[name].update(dedup_conflict_penalty=sum(penalties.values()))
    fields = ["stage", "surviving_B_claims", "incremental_B_claims", "weighted_atomic_recall",
              "adjusted_net_score", "incremental_adjusted_net_points", "dedup_conflict_penalty"]
    output = ROOT / f"scoring-{SIZE}" / "stage_contributions.csv"
    previous_claims = previous_net = 0
    with output.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for name, counts in cumulative.items():
            net = counts["graded_hit"] - counts["dedup_conflict_penalty"]
            writer.writerow({"stage": name, "surviving_B_claims": counts["raw"],
                             "incremental_B_claims": counts["raw"] - previous_claims,
                             "weighted_atomic_recall": counts["graded_hit"] / counts["graded_total"],
                             "adjusted_net_score": net / counts["graded_total"],
                             "incremental_adjusted_net_points": net - previous_net,
                             "dedup_conflict_penalty": counts["dedup_conflict_penalty"]})
            previous_claims, previous_net = counts["raw"], net
    metrics = review.csv_rows(output.parent / f"ISC113_{SIZE}dialogue_adjusted_metrics.csv")
    official = next(row for row in metrics if row["configuration"] == METHOD)
    review.verify(previous_claims == int(float(official["raw_predictions"]))
                  and abs(previous_net - float(official["adjusted_net_points"])) < 1e-9,
                  "Cumulative stage scores failed to reproduce the official result")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("prepare", "recover-inference", "verify-predictions", "evaluate"))
    parser.add_argument("--prompt-key", action="store_true")
    parser.add_argument("--codex", default="codex")
    parser.add_argument("--workers", type=int, choices=range(1, 4), default=3)
    parser.add_argument("--wait-for-quota", action="store_true")
    args = parser.parse_args()
    if args.phase == "prepare":
        prepare()
    elif args.phase == "recover-inference":
        key = get_api_key(args.prompt_key)
        with audit_lock(ROOT):
            infer(ROOT, FormatRecoveryClient(key, RUN_ID), args.workers)
    else:
        validate_predictions()
        if args.phase == "evaluate":
            review.evaluate(ROOT, SIZE, args.codex, args.workers, args.wait_for_quota)
            write_ranked_comparison()
            write_stage_contributions()


if __name__ == "__main__":
    main()
