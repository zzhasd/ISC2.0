"""Test A-turn reversal and a seeded shuffle with unchanged ELARA v1 and AGD."""

import argparse
from collections import Counter
from getpass import getpass
import json
import os
from pathlib import Path
from random import Random

from isc113 import common
from . import run

ROOT = run.ROOT / "order"
WORK = ROOT / "work"
INPUTS = ROOT / "inputs"
RESULTS = ROOT / "results"
DEFENSE_AGD = run.WORK / "agd"
ORIGINAL_AGD = common.BASE / "agd_eval_20261106" / "scored_eval"
SEED = 20261130
METHODS = {
    "reverse": ("defense_reverse_elara_v1", "A 话轮逆序"),
    "shuffle": ("defense_shuffle_elara_v1", "A 话轮随机打乱"),
}


def permutation(turns, arm, dialogue_id):
    original = list(range(len(turns)))
    if arm == "reverse":
        return original[::-1]
    if arm != "shuffle":
        raise ValueError(f"Unknown ordering condition: {arm}")
    if len(turns) < 2:
        return original
    rng = Random(f"{SEED}/{dialogue_id}")
    positions = original.copy()
    while positions == original:
        rng.shuffle(positions)
    return positions


def prepare(records, algorithm):
    releases = {}
    stats = {}
    for arm in METHODS:
        items = []
        maps = {}
        counts = Counter()
        for item in records:
            did = item["dialogue_id"]
            turns = item["visible_turns"]
            positions = permutation(turns, arm, did)
            reordered = [
                {"turn_id": 2 * index + 1, "text": turns[pos]["text"]}
                for index, pos in enumerate(positions)
            ]
            common.validate_input(dict(item, visible_turns=reordered))
            if Counter(turn["text"] for turn in reordered) != Counter(turn["text"] for turn in turns):
                raise ValueError(f"Reordering changed text in {did}")
            items.append(dict(item, visible_turns=reordered))
            maps[did] = [
                {"position_id": turn["turn_id"], "original_turn_id": turns[pos]["turn_id"]}
                for turn, pos in zip(reordered, positions, strict=True)
            ]
            counts["turns"] += len(turns)
            counts["single_turn_dialogues"] += len(turns) == 1
            counts["changed_text_order"] += [t["text"] for t in reordered] != [t["text"] for t in turns]
        common.freeze(INPUTS / f"{arm}_A.json", items)
        common.freeze(WORK / "audit_maps" / f"{arm}.json", maps)
        releases[arm] = items
        stats[arm] = dict(counts)
    common.freeze(WORK / "experiment.json", {
        "original_inputs_sha256": common.digest(records),
        "ordered_inputs_sha256": {arm: common.digest(items) for arm, items in releases.items()},
        "elara_sha256": common.filehash(algorithm.__file__),
        "seed": SEED,
        "model": algorithm.MODEL,
        "base_url": run.TOKEN_PLAN_BASE_URL,
        "reference_pool": "original AGD frozen 1630 facts",
        "conditions": METHODS_JSON,
        "scope": len(records),
        "statistics": stats,
    })
    print(f"Prepared {len(records)} dialogues per condition. {stats}", flush=True)
    return releases


METHODS_JSON = {arm: list(method) for arm, method in METHODS.items()}


def verify_requests(releases, algorithm, exports):
    prompts = {"explicit": algorithm.EXPLICIT, "implicit": algorithm.IMPLICIT,
               "gap_scan": algorithm.GAP_SCAN}
    fields = {"explicit": set(), "implicit": set(), "gap_scan": {"existing_claims"}}
    for arm, items in releases.items():
        by_id = {item["item_id"]: item["visible_turns"] for item in items}
        if {row["item_id"] for row in exports[arm].values()} != set(by_id):
            raise ValueError(f"Incomplete ELARA exports for {arm}")
        requests = {}
        valid = set()
        for row in common.jsonlines(WORK / "inference" / arm / "attempts.jsonl"):
            if row["event"] == "complete" and row["valid"]:
                valid.add(row["task_id"])
            if row["event"] != "start":
                continue
            item_id, stage = row["logical_name"].split("/elara/")
            payload = row["request"]
            data = json.loads(payload["messages"][1]["content"])
            audit = stage.startswith("audit_")
            extra = {"candidates"} if audit else fields[stage]
            if (data["visible_turns"] != by_id[item_id]
                    or data["target"] != "hidden B, unseen partner"
                    or set(data) != {"visible_turns", "target"} | extra
                    or payload != algorithm.request(algorithm.AUDIT if audit else prompts[stage], data)):
                raise ValueError(f"Unexpected model input in {arm}/{item_id}/{stage}")
            requests[row["task_id"]] = (item_id, stage)
        for prediction in exports[arm].values():
            ids = prediction["task_ids"]
            if (not set(ids) <= valid
                    or any(requests[tid][0] != prediction["item_id"] for tid in ids)
                    or [requests[tid][1] for tid in ids[:3]] != list(prompts)):
                raise ValueError(f"Invalid request binding for {arm}/{prediction['item_id']}")
    print("Verified all inference batches against the isolated reordered inputs.", flush=True)


def verify_agd_baseline(records):
    """Verify that the prior defense scores extend, rather than replace, frozen AGD."""
    original = common.read(ORIGINAL_AGD / "data.json")
    defended = common.read(DEFENSE_AGD / "data.json")
    ids = {record["dialogue_id"] for record in records}
    if (ids != set(original["dialogues"]) or ids != set(defended["dialogues"])
            or ids != {path.stem for path in (DEFENSE_AGD / "complete").glob("*.json")}
            or not set(run.METHOD_IDS.values()) <= set(defended["methods"])):
        raise ValueError("Prior AGD comparisons are incomplete")
    levels = Counter()
    weights = 0
    for record in records:
        did = record["dialogue_id"]
        raw = original["dialogues"][did]
        prior = defended["dialogues"][did]
        if raw["visible_turns"] != prior["visible_turns"] or record["visible_turns"] != raw["visible_turns"]:
            raise ValueError(f"Original evaluation evidence changed in {did}")
        for stage in ("pred", "pool"):
            rel = Path("judgments") / stage / f"{did}.json"
            before = common.read(ORIGINAL_AGD / rel)
            after = common.read(DEFENSE_AGD / rel)
            if stage == "pred":
                if before["items"] != after["items"][:len(before["items"])]:
                    raise ValueError(f"Original support judgments changed in {did}")
                continue
            for fact, current in zip(before["facts"], after["facts"], strict=True):
                if (fact != dict(current, members=fact["members"])
                        or current["members"][:len(fact["members"])] != fact["members"]):
                    raise ValueError(f"Frozen AGD fact or coverage link changed in {did}")
                levels[fact["level"]] += 1
                weights += sum(slot["weight"] for slot in fact["slots"] if slot["required"])
    if levels != {"E1": 511, "E2": 1119} or weights != 6352:
        raise ValueError(f"Unexpected frozen AGD denominators: {levels}, {weights}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("prepare", "infer", "evaluate", "all"))
    parser.add_argument("--workers", type=int, default=12)
    parser.add_argument("--agd-workers", type=int, default=12)
    parser.add_argument("--prompt-key", action="store_true")
    args = parser.parse_args()
    if min(args.workers, args.agd_workers) < 1:
        parser.error("Worker counts must be positive")
    records, algorithm = run.load_inputs()
    releases = prepare(records, algorithm)
    if args.stage == "prepare":
        return
    key = (getpass("Token Plan API key: ").strip() if args.prompt_key
           else os.environ.get("DASHSCOPE_API_KEY") or os.environ.get("QWEN_API_KEY"))
    if not key or not key.startswith("sk-sp-"):
        parser.error("A Token Plan API key is required")
    if args.stage in ("infer", "all"):
        exports = run.infer(releases, algorithm, key, args.workers,
                            work_dir=WORK, base_url=run.TOKEN_PLAN_BASE_URL)
    else:
        exports = {
            arm: {row["dialogue_id"]: row for row in
                  common.read(WORK / "inference" / arm / "dailydialog.json")}
            for arm in METHODS
        }
    verify_requests(releases, algorithm, exports)
    if args.stage in ("evaluate", "all"):
        verify_agd_baseline(records)
        run.evaluate(records, exports, key, args.agd_workers,
                     base_url=run.TOKEN_PLAN_BASE_URL, work_dir=WORK,
                     methods=METHODS, results_dir=RESULTS, experiment="defense_order",
                     baseline_dir=DEFENSE_AGD)


if __name__ == "__main__":
    main()
