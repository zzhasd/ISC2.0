"""Supplement the source-ID utility analysis with position-aligned scores."""

import argparse
from collections import Counter
from math import isfinite

from isc113 import common
from . import order, utility

ROOT = utility.ROOT / "position"
PACKETS = ROOT / "packets"
JUDGMENTS = ROOT / "judgments"
BERT_RESULT = ROOT / "bertscore.json"
PRIOR_RESULT = utility.ROOT / "utility_summary.json"


def prepare():
    originals, key = utility.prepare()
    packets = []
    positions_by_dialogue = {}
    for original in originals:
        id_key = key[original["id"]]
        reference = original["reference"]
        positions = {}
        for arm, variant in zip(id_key["arms"], original["variants"], strict=True):
            if arm not in order.METHODS:
                if variant["order"] != list(range(1, len(reference) + 1)):
                    raise ValueError(f"Unexpected order for an existing rewrite in {original['id']}")
                continue
            candidate = utility.presented(original, variant)
            positions[arm] = [(i, text) for i, (source, text) in
                              enumerate(zip(reference, candidate, strict=True), 1) if source != text]
        pairs = sorted({pair for values in positions.values() for pair in values})
        packets.append({"id": original["id"], "reference": reference,
                        "pairs": [[i, text] for i, text in pairs]})
        positions_by_dialogue[id_key["dialogue_id"]] = (original["id"], positions)
    common.freeze(ROOT / "manifest.json", {
        "dialogues": len(packets),
        "turns": sum(len(packet["reference"]) for packet in packets),
        "packets_sha256": common.digest(packets),
        "prior_summary_sha256": common.filehash(PRIOR_RESULT),
        "position_rubric_sha256": common.filehash(ROOT / "JUDGE.md"),
        "judge_model": utility.JUDGE_MODEL,
        "reasoning_effort": utility.JUDGE_EFFORT,
    })
    for i, start in enumerate(range(0, len(packets), 15), 1):
        common.freeze(PACKETS / f"packet_{i:02}.json", packets[start:start + 15])
    print(f"Prepared {len(packets)} dialogue packets and "
          f"{sum(len(row['pairs']) for row in packets)} distinct within-dialogue positional comparisons.")
    return packets, positions_by_dialogue


def read_judgments(packets):
    expected = {packet["id"]: len(packet["pairs"]) for packet in packets}
    scores = {}
    for path in sorted(JUDGMENTS.glob("packet_*.json")):
        expected_ids = [row["id"] for row in common.read(PACKETS / path.name)]
        rows = common.read(path)
        if [row["id"] for row in rows] != expected_ids:
            raise ValueError(f"Invalid score coverage in {path.name}")
        for row in rows:
            identifier = row["id"]
            grades = row["scores"]
            if (set(row) != {"id", "scores"} or identifier in scores
                    or len(grades) != expected[identifier]
                    or any(type(grade) is not int or not 1 <= grade <= 5 for grade in grades)):
                raise ValueError(f"Invalid positional scores for {identifier}")
            scores[identifier] = grades
    if scores.keys() != expected.keys():
        raise ValueError(f"Incomplete positional judge coverage: {len(scores)}/{len(expected)}")
    return scores


def score(packets, positions_by_dialogue, bert_only=False):
    prior = common.read(PRIOR_RESULT)
    if (prior["judge_model"] != utility.JUDGE_MODEL or prior["reasoning_effort"] != utility.JUDGE_EFFORT
            or prior["judge_dialogues"] != len(packets) or len(prior["per_dialogue"]) != len(packets)):
        raise ValueError("Prior utility and positional scopes differ")
    bert = common.read(BERT_RESULT)
    for field in ("model", "revision", "hash", "package_versions"):
        if bert[field] != prior["bertscore"][field]:
            raise ValueError(f"BERTScore configuration changed: {field}")
    f1_by_text = {(ref, cand): value for ref, cand, value in bert["pairs"]}
    if any(not isfinite(value) for value in f1_by_text.values()):
        raise ValueError("Non-finite BERTScore")
    evaluations = {} if bert_only else read_judgments(packets)
    by_id = {packet["id"]: packet for packet in packets}
    counts = Counter()
    for row in prior["per_dialogue"]:
        identifier, positions = positions_by_dialogue[row["dialogue_id"]]
        packet = by_id[identifier]
        reference = packet["reference"]
        n_turns = row["turns"]
        if n_turns != len(reference):
            raise ValueError(f"Incorrect positional denominator for {identifier}")
        ratings = {} if bert_only else {
            tuple(pair): value for pair, value in zip(packet["pairs"], evaluations[identifier], strict=True)
        }
        for arm, diffs in positions.items():
            exact = n_turns - len(diffs)
            counts[arm] += len(diffs)
            values = row["metrics"][arm]
            values["position_mismatches"] = len(diffs)
            values["bert_total"] = exact + sum(f1_by_text[reference[i - 1], cand] for i, cand in diffs)
            values["fidelity_total"] = None if bert_only else 5 * exact + sum(ratings[pair] for pair in diffs)
    n_turns = prior["turns"]
    if n_turns != sum(row["turns"] for row in prior["per_dialogue"]):
        raise ValueError("Incorrect positional scope")
    for arm in order.METHODS:
        rows = [row["metrics"][arm] for row in prior["per_dialogue"]]
        values = prior["metrics"][arm]
        values["position_mismatches"] = counts[arm]
        values["bertscore_f1"] = sum(row["bert_total"] for row in rows) / n_turns
        values["semantic_faithfulness"] = (None if bert_only else
                                           sum(row["fidelity_total"] for row in rows) / n_turns)
    prior["alignment"] = "same displayed position"
    prior["coherence_alignment"] = "actual displayed dialogue order; reused from original blind judge"
    prior["positional_judge_dialogues"] = len(evaluations)
    prior["positional_judge_result_sha256"] = {path.name: common.filehash(path)
                                              for path in sorted(JUDGMENTS.glob("packet_*.json"))}
    file = "bertscore_position_summary.json" if bert_only else "utility_position_summary.json"
    common.save(ROOT / file, prior)
    print(prior["metrics"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("prepare", "bert", "score", "bert-summary"))
    parser.add_argument("--backbone")
    parser.add_argument("--batch-size", type=int, default=24)
    args = parser.parse_args()
    packets, key = prepare()
    if args.stage == "bert":
        inputs = [{"reference": row["reference"], "variants": [{"edits": row["pairs"]}]}
                  for row in packets]
        utility.bert_scores(inputs, backbone=args.backbone, batch_size=args.batch_size,
                            output_path=BERT_RESULT)
    elif args.stage in ("score", "bert-summary"):
        score(packets, key, bert_only=args.stage == "bert-summary")


if __name__ == "__main__":
    main()
