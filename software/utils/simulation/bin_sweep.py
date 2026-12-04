"""Runs bin_drop.py for every combination of a grid of parameters, in parallel, one JSON line per run.

    python bin_sweep.py '{"bin_dx":[0,-10],"mu_pla":[0.2,0.55],"stack":[0,40,80],"seed":[1,2],"cards":[5]}' out.jsonl
"""
import itertools
import json
import sys
from multiprocessing import Pool
import bin_drop


def one(p):
    q = dict(bin_drop.DEFAULT)
    q.update(p)
    return {'p': p, 'r': bin_drop.run(q)}


if __name__ == '__main__':
    grid = json.loads(sys.argv[1])
    keys = list(grid)
    combos = []
    for values in itertools.product(*(grid[k] for k in keys)):
        combos.append(dict(zip(keys, values)))
    with Pool() as pool, open(sys.argv[2], 'w') as f:
        for res in pool.imap_unordered(one, combos):
            f.write(json.dumps(res) + '\n')
            f.flush()
