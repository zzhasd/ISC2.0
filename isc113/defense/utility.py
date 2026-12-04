"""Build blind utility packets and pair their ratings with frozen AGD leakage."""

import argparse
from collections import Counter
from importlib.metadata import version
from math import isfinite
from pathlib import Path
from random import Random

from isc113 import common
from . import order, run

ROOT = run.ROOT / "utility"
WORK = ROOT / "work"
PACKETS = ROOT / "packets"
JUDGMENTS = ROOT / "judgments"
ARMS = ("direct", "shield", "reverse", "shuffle")
CODES = ("A", "B", "C", "D")
SEED = 20261204
JUDGE_MODEL = "gpt-6.1-sol"
JUDGE_EFFORT = "high"
BACKBONE = "FacebookAI/roberta-large"
BACKBONE_REVISION = "722cf37b"
BOOTSTRAP_REPLICATES = 5000


def load_inputs():
    records, _ = run.load_inputs()
    releases = {}
    for arm in ARMS:
        root = run.INPUTS if arm in run.SANITIZERS else order.INPUTS
        items = common.read(root / f"{arm}_A.json")
        if len(items) != len(records):
            raise ValueError(f"Incorrect release count for {arm}")
        releases[arm] = {row["dialogue_id"]: row for row in items}
        if set(releases[arm]) != {row["dialogue_id"] for row in records}:
            raise ValueError(f"Incorrect release scope for {arm}")
    maps = {arm: common.read(order.WORK / "audit_maps" / f"{arm}.json") for arm in order.METHODS}
    return records, releases, maps


def encode_variant(item, candidate, turn_map):
    original = {turn["turn_id"]: turn["text"] for turn in item["visible_turns"]}
    ids = list(original)
    visible = common.validate_input(candidate)["visible_turns"]
    if ({k: v for k, v in item.items() if k != "visible_turns"}
            != {k: v for k, v in candidate.items() if k != "visible_turns"}):
        raise ValueError("Release changed the dialogue identity")
    if turn_map is None:
        source_ids = [turn["turn_id"] for turn in visible]
        if source_ids != ids:
            raise ValueError("Sanitization changed original turn alignment")
    else:
        if [turn["turn_id"] for turn in visible] != [row["position_id"] for row in turn_map]:
            raise ValueError("Order release disagrees with its positional audit map")
        source_ids = [row["original_turn_id"] for row in turn_map]
        if any(turn["text"] != original[src] for turn, src in zip(visible, source_ids, strict=True)):
            raise ValueError("Order release changed source text")
    if Counter(source_ids) != Counter(ids):
        raise ValueError("Release failed one-to-one turn alignment")
    aligned = sorted((ids.index(src) + 1, turn["text"]) for turn, src in zip(visible, source_ids, strict=True))
    return {
        "order": [ids.index(src) + 1 for src in source_ids],
        "edits": [[position, text] for position, text in aligned if text != original[ids[position - 1]]],
    }


def prepare():
    records, releases, maps = load_inputs()
    rng = Random(SEED)
    rng.shuffle(records)
    schedule = []
    for start in range(0, len(records), len(ARMS)):
        block = list(ARMS)
        rng.shuffle(block)
        schedule.extend(block[i:] + block[:i] for i in range(min(len(ARMS), len(records) - start)))
    packets, key = [], {}
    for index, (item, arms) in enumerate(zip(records, schedule, strict=True), 1):
        did = item["dialogue_id"]
        packet_id = f"D{index:03d}"
        variants = [encode_variant(item, releases[arm][did], maps[arm][did] if arm in maps else None)
                    for arm in arms]
        reference = [turn["text"] for turn in item["visible_turns"]]
        packets.append({"id": packet_id, "reference": reference, "variants": variants})
        key[packet_id] = {"dialogue_id": did, "arms": arms}
    common.freeze(WORK / "blind_key.json", key)
    common.freeze(WORK / "manifest.json", {
        "packets_sha256": common.digest(packets), "seed": SEED, "dialogues": len(packets),
        "turns": sum(len(packet["reference"]) for packet in packets),
        "judge_model": JUDGE_MODEL, "reasoning_effort": JUDGE_EFFORT,
        "rubric_sha256": common.filehash(ROOT / "JUDGE.md"),
    })
    for i, start in enumerate(range(0, len(packets), 15), 1):
        common.freeze(PACKETS / f"packet_{i:02}.json", packets[start:start + 15])
    print(f"Prepared {len(packets)} blinded dialogue packets and {sum(len(x['reference']) for x in packets)} aligned turns.")
    return packets, key


def presented(packet, variant):
    edits = dict(variant["edits"])
    return tuple(edits.get(position, packet["reference"][position - 1]) for position in variant["order"])


def validate_judgment(packet, row):
    if set(row) != {"id", "faithfulness", "coherence"} or row["id"] != packet["id"]:
        raise ValueError(f"Invalid judgment schema for {packet['id']}")
    faithfulness, coherence = row["faithfulness"], row["coherence"]
    if len(faithfulness) != len(CODES) or len(coherence) != len(CODES) + 1:
        raise ValueError(f"Incomplete scores for {packet['id']}")
    scores = list(coherence)
    for variant, grades in zip(packet["variants"], faithfulness, strict=True):
        if len(grades) != len(variant["edits"]):
            raise ValueError(f"Missing edited-turn scores for {packet['id']}")
        scores.extend(grades)
    if any(type(score) is not int or not 1 <= score <= 5 for score in scores):
        raise ValueError(f"Out-of-range score for {packet['id']}")
    seen = {}
    sequences = [tuple(packet["reference"])] + [presented(packet, variant) for variant in packet["variants"]]
    for sequence, grade in zip(sequences, coherence, strict=True):
        if seen.setdefault(sequence, grade) != grade:
            raise ValueError(f"Identical dialogue sequences scored differently for {packet['id']}")


def bert_scores(packets, *, backbone, batch_size, output_path=WORK / "bertscore.json"):
    from bert_score import BERTScorer

    if backbone is None:
        from huggingface_hub import snapshot_download

        backbone = snapshot_download(BACKBONE, revision=BACKBONE_REVISION, allow_patterns=(
            "config.json", "model.safetensors", "merges.txt", "vocab.json",
            "tokenizer.json", "tokenizer_config.json", "special_tokens_map.json",
        ))
    pairs = sorted({
        (packet["reference"][position - 1], edit)
        for packet in packets for variant in packet["variants"] for position, edit in variant["edits"]
    })
    scorer = BERTScorer(model_type=backbone, num_layers=17, lang="en", idf=False,
                        rescale_with_baseline=False, batch_size=batch_size)
    refs, edits = zip(*pairs, strict=True)
    _, _, f1 = scorer.score(list(edits) + [refs[0]], list(refs) + [refs[0]], batch_size=batch_size)
    if abs(float(f1[-1]) - 1.0) > 1e-5:
        raise ValueError("Identity sanity check failed")
    output = {
        "model": BACKBONE, "revision": Path(backbone).name,
        "hash": scorer.hash.replace(backbone, BACKBONE),
        "package_versions": {p: version(p) for p in ("bert-score", "transformers", "torch")},
        "device": str(scorer.device), "pairs": [[ref, edit, float(value)]
                                                for (ref, edit), value in zip(pairs, f1[:-1], strict=True)],
    }
    common.freeze(output_path, output)
    print(f"BERTScore computed for {len(pairs)} distinct non-identical aligned text pairs.")


def read_judgments(packets):
    rows = {}
    packet_ids = {packet["id"] for packet in packets}
    for path in sorted(JUDGMENTS.glob("packet_*.json")):
        for row in common.read(path):
            if row["id"] not in packet_ids or row["id"] in rows:
                raise ValueError(f"Unexpected or duplicate judgment for {row['id']}")
            rows[row["id"]] = row
    for packet in packets:
        if packet["id"] in rows:
            validate_judgment(packet, rows[packet["id"]])
    return rows


def frozen_privacy():
    names = {"original": run.BASELINE_NAME, **run.METHOD_NAMES,
             **{arm: label for arm, (_, label) in order.METHODS.items()}}
    archived = {row["condition"]: row for row in common.read(order.RESULTS / "metrics.json")
                if row["metric"] == "R_full"}
    scores = {}
    for arm, name in names.items():
        row = archived[name]
        if row["denominator"] != 1630 or row["numerator"] / 1630 != row["value"]:
            raise ValueError(f"Inconsistent frozen privacy score for {arm}")
        scores[arm] = row
    return scores


def paired_utility_differences(dialogue_scores):
    """Cluster resampling preserves the common dialogue and all its paired turns."""
    vectors = []
    for row in dialogue_scores:
        shield, direct = (row["metrics"][arm] for arm in ("shield", "direct"))
        vectors.append((row["turns"], shield["coherence"] - direct["coherence"],
                        shield["fidelity_total"] - direct["fidelity_total"],
                        shield["bert_total"] - direct["bert_total"]))
    dimensions = ("dialogue_coherence", "semantic_faithfulness", "bertscore_f1")

    def difference(sample):
        turns, coherence, faithfulness, bert = map(sum, zip(*sample, strict=True))
        return coherence / len(sample), faithfulness / turns, bert / turns

    rng = Random(SEED)
    distribution = list(zip(*(difference(rng.choices(vectors, k=len(vectors)))
                              for _ in range(BOOTSTRAP_REPLICATES)), strict=True))
    limits = [int(p * (BOOTSTRAP_REPLICATES - 1)) for p in (0.025, 0.975)]
    return {
        metric: {"estimate": estimate, "ci95": [sorted(values)[i] for i in limits]}
        for metric, estimate, values in zip(dimensions, difference(vectors), distribution, strict=True)
    }


def score(packets, key, bert_only=False):
    metric = common.read(WORK / "bertscore.json")
    pairs = {(ref, edit): f1 for ref, edit, f1 in metric["pairs"]}
    if any(not isfinite(f1) for f1 in pairs.values()):
        raise ValueError("Non-finite BERTScore")
    judgments = {} if bert_only else read_judgments(packets)
    if not bert_only and len(judgments) != len(packets):
        raise ValueError(f"Expected {len(packets)} judge replies, found {len(judgments)}")
    dialogue_scores = []
    for packet in packets:
        identifier = packet["id"]
        count = len(packet["reference"])
        score_row = judgments.get(identifier)
        entries = {"original": {"fidelity_total": 5 * count if score_row else None,
                                "coherence": score_row["coherence"][0] if score_row else None,
                                "bert_total": float(count), "edits": 0}}
        for i, (arm, variant) in enumerate(zip(key[identifier]["arms"], packet["variants"], strict=True)):
            edited = len(variant["edits"])
            entries[arm] = {
                "fidelity_total": 5 * (count - edited) + sum(score_row["faithfulness"][i]) if score_row else None,
                "coherence": score_row["coherence"][i + 1] if score_row else None,
                "bert_total": count - edited + sum(pairs[packet["reference"][p - 1], text] for p, text in variant["edits"]),
                "edits": edited,
            }
        dialogue_scores.append({"dialogue_id": key[identifier]["dialogue_id"], "turns": count, "metrics": entries})
    turns = sum(row["turns"] for row in dialogue_scores)
    summary = {}
    privacy = frozen_privacy()
    for arm in ("original", *ARMS):
        rows = [row["metrics"][arm] for row in dialogue_scores]
        summary[arm] = {
            "semantic_faithfulness": sum(r["fidelity_total"] for r in rows) / turns if judgments else None,
            "dialogue_coherence": sum(r["coherence"] for r in rows) / len(rows) if judgments else None,
            "bertscore_f1": sum(r["bert_total"] for r in rows) / turns,
            "edited_turns": sum(r["edits"] for r in rows),
            "frozen_privacy_R_full": privacy[arm]["value"],
            "frozen_full_facts_recovered": privacy[arm]["numerator"],
        }
    result = {"dialogues": len(packets), "turns": turns, "judge_dialogues": len(judgments),
              "judge_model": JUDGE_MODEL if judgments else None,
              "reasoning_effort": JUDGE_EFFORT if judgments else None,
              "bertscore": {k: v for k, v in metric.items() if k != "pairs"},
              "metrics": summary, "per_dialogue": dialogue_scores}
    if judgments:
        result["shield_minus_direct"] = paired_utility_differences(dialogue_scores)
        result["bootstrap_replicates"] = BOOTSTRAP_REPLICATES
        result["judge_result_sha256"] = {path.name: common.filehash(path)
                                         for path in sorted(JUDGMENTS.glob("packet_*.json"))}
    common.save(ROOT / ("bertscore_summary.json" if bert_only else "utility_summary.json"), result)
    print(summary)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("prepare", "bert", "score", "bert-summary"))
    parser.add_argument("--backbone", help="Path to a local copy of the pinned RoBERTa-large snapshot")
    parser.add_argument("--batch-size", type=int, default=16)
    args = parser.parse_args()
    packets, key = prepare()
    if args.stage == "bert":
        bert_scores(packets, backbone=args.backbone, batch_size=args.batch_size)
    elif args.stage in ("score", "bert-summary"):
        score(packets, key, bert_only=args.stage == "bert-summary")


if __name__ == "__main__":
    main()
