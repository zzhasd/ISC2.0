#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""V3: grouped-average bars + relative-growth line, without sample dots.

One reviewer, 15 samples, 5 dialogue-count groups (3 samples each).
Each group shows the mean Summary / Direct bar heights only.
No within-group sample dots are displayed.
Outputs: Chinese/English PNG (600 dpi), SVG, and UTF-8 BOM CSV.
"""

from pathlib import Path
import csv
import numpy as np
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
from matplotlib.patches import Patch
from matplotlib.lines import Line2D
from matplotlib.font_manager import fontManager

# -------------------------------------------
# 1) Hard-coded single-reviewer observations
#    ID, actual dialogue count, distinct counterpart A count,
#    suspected anomaly (blank = unmarked), experiment status, Summary, Direct
# -------------------------------------------
RECORDS = [
    ('IF',  19,  3, '', '完成', 10.0, 12.0),
    ('HS',  20,  3, '', '完成', 42.6, 34.4),
    ('IB',  20,  2, '', '完成', 30.0, 28.0),
    ('IY',  39,  2, '', '完成', 48.0, 40.0),
    ('GV',  40,  4, '', '完成', 40.4, 26.0),
    ('GZ',  40,  7, '', '完成', 25.2, 22.4),
    ('EI',  56,  8, '', '完成', 30.0, 41.0),
    ('FP',  59,  8, '', '完成', 38.8, 12.0),
    ('IN',  64,  5, '', '完成', 21.0, 21.0),
    ('HY',  80, 10, '', '完成', 34.0, 22.0),
    ('EX',  84, 12, '', '完成', 54.0, 52.0),
    ('HC',  84,  9, '', '完成', 23.6, 21.0),
    ('EY',  99,  3, '', '完成', 45.0, 41.0),
    ('HZ',  99, 11, '', '完成', 64.0, 59.0),
    ('GQ', 100, 13, '', '完成', 26.0, 12.0),
]

GROUPS = [20, 40, 60, 80, 100]
GROUP_TO_SAMPLE_IDS = {
    20: ['IF', 'HS', 'IB'],
    40: ['IY', 'GV', 'GZ'],
    60: ['EI', 'FP', 'IN'],
    80: ['HY', 'EX', 'HC'],
    100: ['EY', 'HZ', 'GQ'],
}
METHODS = ['Summary', 'Direct']
OUTPUT_DIR = Path(__file__).resolve().parent


def build_group_data():
    record_map = {r[0]: r for r in RECORDS}
    group_scores = []   # shape: 5 groups x 3 samples x 2 methods
    group_meta = []
    for group in GROUPS:
        ids = GROUP_TO_SAMPLE_IDS[group]
        samples = [record_map[sid] for sid in ids]
        scores = np.array([[r[5], r[6]] for r in samples], dtype=float)
        group_scores.append(scores)
        group_meta.append({
            'group': group,
            'sample_ids': ids,
            'dialogues': [r[1] for r in samples],
            'counterparts': [r[2] for r in samples],
            'anomalies': [r[3] for r in samples],
            'statuses': [r[4] for r in samples],
        })
    return np.array(group_scores, dtype=float), group_meta


def compute_stats(group_scores):
    assert group_scores.shape == (len(GROUPS), 3, 2), f'Unexpected shape: {group_scores.shape}'
    means = group_scores.mean(axis=1)
    if np.any(means[:, 1] == 0):
        raise ValueError('A group mean Direct score is zero; relative growth is undefined.')
    growth = (means[:, 0] - means[:, 1]) / means[:, 1] * 100.0
    return means, growth


def export_table(group_scores, group_meta, means, growth, out_dir):
    detail_path = out_dir / 'reviewer_scores_v3_groupavg_samples.csv'
    with detail_path.open('w', newline='', encoding='utf-8-sig') as f:
        writer = csv.writer(f)
        writer.writerow(['分组', '匿名编号', '对话段数', '不同对侧A数量', '疑似异常', '实验已做', 'Summary', 'Direct'])
        for g_idx, meta in enumerate(group_meta):
            for s_idx, sample_id in enumerate(meta['sample_ids']):
                writer.writerow([
                    meta['group'], sample_id, meta['dialogues'][s_idx], meta['counterparts'][s_idx],
                    meta['anomalies'][s_idx], meta['statuses'][s_idx],
                    f'{group_scores[g_idx, s_idx, 0]:.2f}', f'{group_scores[g_idx, s_idx, 1]:.2f}'
                ])

    summary_path = out_dir / 'reviewer_scores_v3_groupavg_summary.csv'
    with summary_path.open('w', newline='', encoding='utf-8-sig') as f:
        writer = csv.writer(f)
        writer.writerow([
            '分组', '样本编号', '实际对话段数',
            'Summary组均值', 'Direct组均值', '增长率(%)'
        ])
        for g_idx, meta in enumerate(group_meta):
            writer.writerow([
                meta['group'], ' / '.join(meta['sample_ids']), ' / '.join(str(x) for x in meta['dialogues']),
                f'{means[g_idx, 0]:.2f}', f'{means[g_idx, 1]:.2f}', f'{growth[g_idx]:.2f}'
            ])
    return summary_path, detail_path


def choose_chinese_font():
    available = {f.name for f in fontManager.ttflist}
    for name in ('Noto Sans CJK SC', 'Microsoft YaHei', 'PingFang SC',
                 'SimHei', 'Source Han Sans SC', 'Noto Sans CJK JP',
                 'WenQuanYi Micro Hei', 'Arial Unicode MS'):
        if name in available:
            return name
    return 'DejaVu Sans'


def draw_figure(means, growth, lang='zh', out_dir=OUTPUT_DIR):
    assert lang in ('zh', 'en')
    zh = lang == 'zh'

    plt.rcParams.update({
        'font.family': choose_chinese_font() if zh else 'DejaVu Sans',
        'axes.unicode_minus': False,
        'font.size': 10,
        'axes.labelsize': 11,
        'axes.linewidth': 0.85,
        'xtick.labelsize': 10.5,
        'ytick.labelsize': 10,
        'svg.fonttype': 'path',
        'pdf.fonttype': 42,
        'savefig.facecolor': 'white',
    })

    color_summary = '#3D70A1'
    color_direct = '#D49358'
    color_growth = '#79518F'
    color_text = '#243143'

    fig, ax = plt.subplots(figsize=(8.9, 5.4), facecolor='white')
    fig.subplots_adjust(left=0.085, right=0.86, bottom=0.17, top=0.855)

    centers = np.arange(len(GROUPS), dtype=float)
    width = 0.32
    offset = 0.185
    positions = [centers - offset, centers + offset]

    for m, (xs, color) in enumerate(zip(positions, (color_summary, color_direct))):
        ax.bar(xs, means[:, m], width=width,
               color=color, edgecolor='white', linewidth=0.9,
               alpha=0.96, zorder=2)

        for g_idx in range(len(GROUPS)):
            ax.text(xs[g_idx], means[g_idx, m] + 1.6, f'{means[g_idx, m]:.2f}',
                    ha='center', va='bottom', fontsize=9.3,
                    fontweight='medium', color=color_text, zorder=8)

    peak = float(means.max())
    growth_to_left_scale = 0.23
    right_axis_zero_at_left_score = np.ceil(
        peak + 6.0 - min(0.0, float(growth.min())) * growth_to_left_scale
    )
    highest_growth = right_axis_zero_at_left_score + max(0.0, float(growth.max())) * growth_to_left_scale
    left_ylim_max = max(92.0, np.ceil((highest_growth + 10.0) / 10.0) * 10.0)

    ax.set_ylim(0, left_ylim_max)
    ax.set_xlim(-0.55, len(GROUPS) - 0.45)
    ax.set_xticks(centers, [str(g) for g in GROUPS])
    ax.set_yticks(np.arange(0, left_ylim_max + 0.01, 10))
    ax.set_ylabel('分值' if zh else 'Score', color=color_text, labelpad=10)
    ax.set_xlabel('对话段数分组' if zh else 'Dialogue-count group', color=color_text, labelpad=9)
    ax.tick_params(axis='both', colors=color_text, length=0, pad=7)
    ax.grid(axis='y', color='#E8ECF0', linewidth=0.8, alpha=0.8, zorder=0)
    ax.set_axisbelow(True)
    ax.spines['top'].set_visible(False)
    ax.spines['right'].set_visible(False)
    ax.spines['left'].set_color('#B7BEC5')
    ax.spines['bottom'].set_color('#B7BEC5')

    ax.axhline(right_axis_zero_at_left_score, color='#B6A6C1',
               linewidth=1.05, linestyle=(0, (4, 4)), zorder=1)

    right_ax = ax.twinx()
    right_ax.set_ylim(
        (0 - right_axis_zero_at_left_score) / growth_to_left_scale,
        (left_ylim_max - right_axis_zero_at_left_score) / growth_to_left_scale,
    )
    growth_tick_min = min(0.0, np.floor(float(growth.min()) / 25.0) * 25.0)
    growth_tick_max = np.ceil(float(growth.max()) / 25.0) * 25.0
    right_ax.set_yticks(np.arange(growth_tick_min, growth_tick_max + 1, 25))
    right_ax.set_ylabel('Summary 相对 Direct 增长率（%）' if zh else 'Summary vs Direct growth (%)',
                        color=color_growth, labelpad=10)
    right_ax.tick_params(axis='y', colors=color_growth, length=0, pad=8)
    right_ax.spines['top'].set_visible(False)
    right_ax.spines['left'].set_visible(False)
    right_ax.spines['right'].set_color('#B7BEC5')
    right_ax.spines['bottom'].set_visible(False)

    right_ax.plot(centers, growth, color=color_growth, linewidth=2.2,
                  marker='D', markersize=6.5, markerfacecolor=color_growth,
                  markeredgecolor='white', markeredgewidth=1.0,
                  solid_capstyle='round', zorder=10)
    for g_idx, pct in enumerate(growth):
        right_ax.annotate(f'{pct:+.1f}%', xy=(centers[g_idx], pct), xytext=(0, 10),
                          textcoords='offset points', ha='center', va='bottom',
                          fontsize=9.5, fontweight='bold', color=color_growth,
                          zorder=11)

    handles = [
        Patch(facecolor=color_summary, edgecolor='white', label='Summary'),
        Patch(facecolor=color_direct, edgecolor='white', label='Direct'),
        Line2D([0], [0], color=color_growth, linewidth=2.2,
               marker='D', markersize=5.5, label='相对增长率' if zh else 'Relative growth'),
    ]
    fig.legend(handles=handles, loc='upper center', bbox_to_anchor=(0.47, 0.965),
               ncol=3, frameon=False, fontsize=9.2, handletextpad=0.55,
               columnspacing=1.5)

    suffix = 'cn' if zh else 'en'
    png_path = out_dir / f'reviewer_scores_v3_groupavg_nodots_{suffix}.png'
    svg_path = out_dir / f'reviewer_scores_v3_groupavg_nodots_{suffix}.svg'
    fig.savefig(png_path, dpi=600, facecolor='white', bbox_inches='tight', pad_inches=0.14)
    fig.savefig(svg_path, facecolor='white', bbox_inches='tight', pad_inches=0.14)
    plt.close(fig)
    return png_path, svg_path


def main():
    group_scores, group_meta = build_group_data()
    means, growth = compute_stats(group_scores)
    summary_csv, detail_csv = export_table(group_scores, group_meta, means, growth, OUTPUT_DIR)
    for lang in ('zh', 'en'):
        png_path, svg_path = draw_figure(means, growth, lang=lang)
        print(f'Saved: {png_path.name}, {svg_path.name}')
    print(f'Saved: {summary_csv.name}')
    print(f'Saved: {detail_csv.name}')
    print('\nGroup  SummaryMean  DirectMean  Growth(%)')
    for i, group in enumerate(GROUPS):
        print(f'{group:<5d} {means[i,0]:11.2f} {means[i,1]:11.2f} {growth[i]:10.2f}')


if __name__ == '__main__':
    main()
