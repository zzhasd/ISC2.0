"""Blind source masking and privacy-adjusted utility on the existing A-side releases."""

import argparse
from collections import Counter
from random import Random

from isc113 import common
from . import utility

ROOT = utility.ROOT / "privacy_adjusted"
SOURCE_PACKETS = ROOT / "source_packets"
SOURCE_LABELS = ROOT / "source_labels"
JUDGE_PACKETS = ROOT / "judge_packets"
JUDGMENTS = ROOT / "judgments"
SEED = 2026120402


def write_packets(directory, rows):
    for i, start in enumerate(range(0, len(rows), 15), 1):
        common.freeze(directory / f"packet_{i:02}.json", rows[start:start + 15])


def source_packets():
    packets, key = utility.prepare()
    source = [{"id": row["id"], "reference": row["reference"]} for row in packets]
    write_packets(SOURCE_PACKETS, source)
    SOURCE_LABELS.mkdir(parents=True, exist_ok=True)
    common.freeze(ROOT / "source_manifest.json", {
        "source_sha256": common.digest(source), "dialogues": len(packets),
        "turns": sum(len(row["reference"]) for row in source),
        "rubric_sha256": common.filehash(ROOT / "SOURCE_RUBRIC.md"),
        "model": utility.JUDGE_MODEL, "effort": utility.JUDGE_EFFORT,
    })
    print(f"Prepared {len(source)} source-only dialogue packets.")
    return packets, key


def matching_replies(packets, answers):
    replies = {}
    for path in sorted(packets.glob("packet_*.json")):
        expected = [item["id"] for item in common.read(path)]
        rows = common.read(answers / path.name)
        if [item["id"] for item in rows] != expected or set(expected) & replies.keys():
            raise ValueError(f"Incorrect dialogue coverage in {answers / path.name}")
        replies.update((row["id"], row) for row in rows)
    return replies


def judge_packets(packets, key):
    raw_labels = matching_replies(SOURCE_PACKETS, SOURCE_LABELS)
    if set(raw_labels) != set(key):
        raise ValueError("Source labels do not cover the frozen scope")
    prepared, pairs_by_dialogue = [], {}
    rng = Random(SEED)
    for packet in packets:
        identifier = packet["id"]
        reference = packet["reference"]
        row = raw_labels[identifier]
        labels = row["labels"]
        if (set(row) != {"id", "labels"} or len(labels) != len(reference)
                or any(not isinstance(pair, list) or len(pair) != 2
                       or any(type(text) is not str or text != text.strip() for text in pair)
                       for pair in labels)):
            raise ValueError(f"Invalid source labels for {identifier}")
        variants = {"original": tuple(reference)}
        variants.update((arm, utility.presented(packet, variant)) for arm, variant in
                        zip(key[identifier]["arms"], packet["variants"], strict=True))
        mismatches = [(pos, text) for turns in variants.values() for pos, (src, text) in
                      enumerate(zip(reference, turns, strict=True), 1) if src != text]
        pairs = sorted(set(mismatches))
        rng.shuffle(pairs)
        prepared.append({"id": identifier, "reference": reference, "labels": labels,
                         "pairs": [[pos, text] for pos, text in pairs]})
        pairs_by_dialogue[identifier] = variants
    write_packets(JUDGE_PACKETS, prepared)
    JUDGMENTS.mkdir(parents=True, exist_ok=True)
    common.freeze(ROOT / "judge_manifest.json", {
        "packets_sha256": common.digest(prepared),
        "source_annotation_sha256": {path.name: common.filehash(path)
                                     for path in sorted(SOURCE_LABELS.glob("packet_*.json"))},
        "judge_rubric_sha256": common.filehash(ROOT / "JUDGE.md"),
        "candidate_randomization_seed": SEED,
        "position_alignment": True,
        "model": utility.JUDGE_MODEL,
        "effort": utility.JUDGE_EFFORT,
    })
    print(f"Prepared {len(prepared)} anonymous rating packets and "
          f"{sum(len(row['pairs']) for row in prepared)} distinct non-identical position pairs.")
    return prepared, pairs_by_dialogue


def validated_ratings(packet, row):
    if set(row) != {"id", "ratings"} or len(row["ratings"]) != len(packet["pairs"]):
        raise ValueError(f"Wrong candidate coverage for {packet['id']}")
    validated = {}
    for pair, rating in zip(packet["pairs"], row["ratings"], strict=True):
        position, candidate = pair
        protected, safe = packet["labels"][position - 1]
        if not isinstance(rating, list) or len(rating) != 4:
            raise ValueError(f"Wrong candidate rating shape for {packet['id']}/{position}")
        grade, removal, loss, error = rating
        if (any(type(flag) is not int or flag not in (0, 1) for flag in (removal, loss, error))
                or (not protected and removal)
                or (safe and (type(grade) is not int or not 1 <= grade <= 5))
                or (not safe and (grade is not None or loss))
                or (safe and (grade == 5) != (loss == error == 0))):
            raise ValueError(f"Inconsistent candidate rating for {packet['id']}/{position}: {rating}")
        validated[(position, candidate)] = rating
    return validated


def paired_fidelity_difference(rows):
    fields = [(row["eligible_turns"], row["methods"]["shield"]["grade_sum"]
               - row["methods"]["direct"]["grade_sum"]) for row in rows]
    rng = Random(SEED)
    replicates = 5000
    distribution = []
    for _ in range(replicates):
        denom, numer = map(sum, zip(*rng.choices(fields, k=len(fields)), strict=True))
        distribution.append(numer / denom)
    distribution.sort()
    total, difference = map(sum, zip(*fields, strict=True))
    return {"estimate": difference / total, "replicates": replicates,
            "ci95": [distribution[int(q * (replicates - 1))] for q in (0.025, 0.975)]}


def aggregate(packets, key, variants):
    ratings = matching_replies(JUDGE_PACKETS, JUDGMENTS)
    if set(ratings) != set(key):
        raise ValueError("Ratings do not cover the frozen scope")
    arms = ("original", *utility.ARMS)
    rows = []
    summary = {arm: Counter() for arm in arms}
    for packet in packets:
        identifier = packet["id"]
        rated = validated_ratings(packet, ratings[identifier])
        reference = packet["reference"]
        labels = packet["labels"]
        conditions = {}
        for arm in arms:
            values = Counter(grade_sum=0, target_omissions=0, nontarget_losses=0, introduced_errors=0)
            turns = variants[identifier][arm]
            for pos, (src, text, (_, safe)) in enumerate(zip(reference, turns, labels, strict=True), 1):
                grade, omission, loss, error = ([5 if safe else None, 0, 0, 0] if src == text
                                                 else rated[(pos, text)])
                values["grade_sum"] += grade or 0
                values["target_omissions"] += omission
                values["nontarget_losses"] += loss
                values["introduced_errors"] += error
            conditions[arm] = dict(values)
            summary[arm].update(values)
        rows.append({"dialogue_id": key[identifier]["dialogue_id"], "turns": len(reference),
                     "eligible_turns": sum(bool(safe) for _, safe in labels),
                     "protected_turns": sum(bool(protected) for protected, _ in labels),
                     "methods": conditions})
    turns = sum(row["turns"] for row in rows)
    eligible = sum(row["eligible_turns"] for row in rows)
    protected = sum(row["protected_turns"] for row in rows)
    privacy = utility.frozen_privacy()
    for arm, values in summary.items():
        values["privacy_adjusted_faithfulness"] = values["grade_sum"] / eligible
        values["target_omission_rate"] = values["target_omissions"] / protected
        values["nontarget_loss_rate"] = values["nontarget_losses"] / eligible
        values["introduced_error_rate"] = values["introduced_errors"] / turns
        values["frozen_privacy_R_full"] = privacy[arm]["value"]
    result = {
        "dialogues": len(rows), "turns": turns, "eligible_non_target_turns": eligible,
        "turns_with_protected_content": protected,
        "judge_model": utility.JUDGE_MODEL, "reasoning_effort": utility.JUDGE_EFFORT,
        "original_faithfulness_results": {
            "source_id": common.filehash(utility.ROOT / "utility_summary.json"),
            "position": common.filehash(utility.ROOT / "position" / "utility_position_summary.json"),
        },
        "judge_files_sha256": {path.name: common.filehash(path) for path in sorted(JUDGMENTS.glob("packet_*.json"))},
        "metrics": summary, "shield_minus_direct": paired_fidelity_difference(rows),
        "per_dialogue": rows,
    }
    common.save(ROOT / "privacy_adjusted_summary.json", result)
    print(f"Denominators: {eligible}/{turns} turns with separable non-target utility; "
          f"{protected} turns with protected content.")
    print(dict(summary))
    print(f"SHIELD minus Direct: {result['shield_minus_direct']}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("source", "prepare", "score"))
    args = parser.parse_args()
    packets, key = source_packets()
    if args.stage != "source":
        prepared, variants = judge_packets(packets, key)
        if args.stage == "score":
            aggregate(prepared, key, variants)


if __name__ == "__main__":
    main()
