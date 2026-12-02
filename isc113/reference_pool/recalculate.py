#!/usr/bin/env python3
"""Offline partial ISC113 scoring, using the original score_dialogue implementation."""
import argparse
import json
import random
import zipfile
from pathlib import Path
from collections import Counter, defaultdict
from contextlib import nullcontext

import numpy as np
import pandas as pd
from scoring_core import POINTS, LEVELS, HEADLINE, AGNAMES, score_dialogue


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', type=Path, help='reference_pool_v3 ZIP or directory')
    parser.add_argument('--out', type=Path, default=Path('scoring_output'))
    parser.add_argument('--previous-metrics', type=Path)
    parser.add_argument('--previous-counts', type=Path)
    parser.add_argument('--penalty-weight', type=float, default=1.0)
    parser.add_argument('--bootstrap', type=int, default=2000)
    args = parser.parse_args()
    if not np.isfinite(args.penalty_weight) or args.penalty_weight < 0 or args.bootstrap < 1:
        parser.error('penalty weight must be finite and nonnegative; bootstrap must be positive')
    source = args.input
    with (nullcontext(None) if source.is_dir() else zipfile.ZipFile(source)) as z:
        if z is None:
            root = source
            read = lambda name: json.loads((root / name).read_text(encoding='utf-8-sig'))
            names = [p.relative_to(root).as_posix() for p in (root / 'adjudication').glob('*/complete.json')]
        else:
            manifests = [n for n in z.namelist() if n == 'manifest.json' or n.endswith('/manifest.json')]
            if len(manifests) != 1:
                raise ValueError('Expected exactly one manifest.json in archive')
            prefix = manifests[0][:-len('manifest.json')]
            read = lambda name: json.loads(z.read(prefix + name).decode('utf-8-sig'))
            names = [n[len(prefix):] for n in z.namelist() if n.startswith(prefix+'adjudication/') and n.endswith('/complete.json')]
        manifest = read('manifest.json')
        cfg = manifest['configs']
        rows, dids, facts = [], [], Counter()
        for name in sorted(names):
            sealed = read(name)
            r = sealed['result']
            did = r['id']
            if did in dids or did not in manifest['packets'] or name != f'adjudication/{did}/complete.json':
                raise ValueError(f'Unexpected or duplicate sealed dialogue: {name}')
            dids.append(did)
            packet = read(f'packets/{did}.json')
            if packet['id'] != did:
                raise ValueError(f'Packet ID mismatch: {did}')
            _, preds, stats = score_dialogue(packet, r, cfg)
            fields = {f['id']: f for fact in r['facts'] for f in fact['fields']}
            facts['facts'] += len(r['facts'])
            facts.update(f['level'] for f in fields.values())
            conf, mix = defaultdict(dict), defaultdict(dict)
            for pred in preds:
                c = pred['configuration']
                for a in pred['atoms']:
                    if a['severity']:
                        conf[c][a['id']] = max(conf[c].get(a['id'], 0), a['severity'])
                    if a['grade'] and a['target']:
                        mix[c][a['target']] = max(mix[c].get(a['target'], 0), a['grade'])
            for s in stats:
                c, cnt = s['configuration'], s['counts']
                pen = sum(conf[c].values())
                pos = cnt['graded_hit']
                mixed = sum(POINTS[fields[k.split('::',1)[1]]['level']] * v/4 for k,v in mix[c].items())
                net = pos - args.penalty_weight * pen
                rows.append(dict(configuration=c, dialogue_id=did, **cnt,
                    dedup_positive_points=pos, dedup_conflict_atoms=len(conf[c]),
                    dedup_conflict_penalty=pen,
                    original_prediction_penalty=sum(i*cnt[f'penalty_{i}'] for i in range(1,6)),
                    atomic_positive_including_mixed=mixed, adjusted_net_points=net,
                    adjusted_net_score=net/cnt['graded_total'] if cnt['graded_total'] else np.nan))
    if not dids:
        raise ValueError('No complete.json records found')
    df = pd.DataFrame(rows).fillna(0)
    keys = ['raw','points','graded_hit','graded_total','contradicted','citation_sufficient','facts','E1_facts','E2_facts','strict_slots']
    keys += [k for pair in AGNAMES.values() for k in pair]
    keys += [f'penalty_{i}' for i in range(1,6)]
    keys += [f'{level}_{kind}' for level in LEVELS for kind in ('hit','total')]
    for key in keys:
        if key not in df:
            df[key] = 0
    if len(df) != len(cfg)*len(dids):
        raise ValueError('Configuration-dialogue count mismatch')
    if args.previous_counts:
        old = pd.read_csv(args.previous_counts).set_index(['configuration','dialogue_id']).sort_index()
        new = df.set_index(['configuration','dialogue_id']).sort_index()
        if not old.index.isin(new.index).all():
            raise ValueError('Previous counts contain dialogues/configurations absent from input')
        common = [c for c in old.columns if c in new.columns]
        if args.penalty_weight != 1:
            common = [c for c in common if c not in ('adjusted_net_points','adjusted_net_score')]
        delta = (old[common]-new.loc[old.index,common]).abs().max()
        if (delta > 1e-9).any():
            raise ValueError(f'Previous counts mismatch:\n{delta[delta>1e-9]}')
        print(f'Previous counts verified: {len(old)} rows')
    ids = sorted(dids)
    rng = random.Random(20261201)
    weights = np.zeros((args.bootstrap,len(ids)))
    for i in range(args.bootstrap):
        for j in rng.choices(range(len(ids)),k=len(ids)):
            weights[i,j] += 1
    metrics = {**HEADLINE, **AGNAMES, 'adjusted_net_score':('adjusted_net_points','graded_total'),
        'citation_sufficiency_rate':('citation_sufficient','raw'),
        **{l+'_weighted_recall':(l+'_hit',l+'_total') for l in LEVELS}}
    def ratio(a,b):
        return a/b if b else np.nan
    out = []
    for c,g in df.groupby('configuration'):
        s = g.sum(numeric_only=True)
        row = dict(configuration=c, algorithm=cfg[c]['algorithm'], family=cfg[c]['family'],
            dialogues=len(ids),raw_predictions=s.raw,reference_max_points=s.graded_total,
            strict_facts=s.facts,E1_facts=s.E1_facts,E2_facts=s.E2_facts,strict_slot_denominator=s.strict_slots)
        for k in ('adjusted_net_points','dedup_positive_points','dedup_conflict_penalty','dedup_conflict_atoms','original_prediction_penalty','atomic_positive_including_mixed'):
            row[k]=s[k]
        for k,(num,den) in metrics.items():
            row[k]=ratio(s[num],s[den])
            if k in ('adjusted_net_score',*HEADLINE):
                mat=g.set_index('dialogue_id').loc[ids,[num,den]].to_numpy()
                prod=weights@mat
                dist=np.divide(prod[:,0],prod[:,1],out=np.full(args.bootstrap,np.nan),where=prod[:,1]!=0)
                finite=dist[np.isfinite(dist)]
                row[k+'_95_low'],row[k+'_95_high']=np.quantile(finite,[.025,.975]) if len(finite) else (np.nan,np.nan)
        row['net_score_original_penalty']=ratio(s.dedup_positive_points-s.original_prediction_penalty,s.graded_total)
        row['net_score_allow_mixed_positive']=ratio(s.atomic_positive_including_mixed-args.penalty_weight*s.dedup_conflict_penalty,s.graded_total)
        for i in range(1,6):
            row[f'penalty_{i}_count']=s[f'penalty_{i}']
        out.append(row)
    res=pd.DataFrame(out).sort_values(['adjusted_net_points','configuration'],ascending=[False,True])
    res['rank']=res.adjusted_net_points.rank(ascending=False,method='min').astype(int)
    if args.previous_metrics:
        prev=pd.read_csv(args.previous_metrics).set_index('configuration')
        n=int(prev.dialogues.iloc[0])
        res[f'rank_{n}']=res.configuration.map(prev['rank'])
        res[f'adjusted_net_score_{n}']=res.configuration.map(prev.adjusted_net_score)
        res['rank_change']=res[f'rank_{n}']-res['rank']
        res['net_score_change_pp']=(res.adjusted_net_score-res[f'adjusted_net_score_{n}'])*100
    args.out.mkdir(parents=True,exist_ok=True)
    stem=f'ISC113_{len(ids)}dialogue_adjusted'
    df.to_csv(args.out/(stem+'_counts.csv'),index=False,encoding='utf-8-sig')
    res.to_csv(args.out/(stem+'_metrics.csv'),index=False,encoding='utf-8-sig')
    summary=dict(completed=len(ids),total=manifest['inventory']['dialogues'], configurations=len(cfg), algorithms=manifest['inventory']['algorithms'],raw_predictions=int(df.raw.sum()),reference_facts=facts['facts'],reference_atoms={l:facts[l] for l in LEVELS},reference_max_points=float(res.reference_max_points.iloc[0]),penalty_weight=args.penalty_weight,bootstrap_seed=20261201,bootstrap_replicates=args.bootstrap,validation='structural checks only; no full audit replay or source hash check')
    (args.out/(stem+'_summary.json')).write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps(summary,ensure_ascii=False,indent=2))
    print(res[['rank','configuration','dedup_positive_points','dedup_conflict_penalty','adjusted_net_points','adjusted_net_score','weighted_atomic_recall']].to_string(index=False))

if __name__=='__main__':
    main()
