"""Counts how bin_sweep.py's cards came to rest, grouped by the given parameters ("?" marks cards still moving).

    python bin_summary.py out.jsonl bin_dx,mu_pla
"""
import collections
import json
import sys

keys = sys.argv[2].split(',') if len(sys.argv) > 2 else []
counts = collections.defaultdict(collections.Counter)
for line in open(sys.argv[1]):
    d = json.loads(line)
    group = []
    for k in keys:
        group.append(d['p'].get(k))
    for r in d['r']:
        counts[tuple(group)][r['state'] + ('' if r['settled'] else '?')] += 1
for group in sorted(counts, key=str):
    total = sum(counts[group].values())
    print(dict(zip(keys, group)), total, dict(counts[group]), f"flat {100 * counts[group]['flat'] / total:.0f}%")
