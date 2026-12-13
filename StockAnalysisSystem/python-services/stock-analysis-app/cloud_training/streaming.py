"""Bounded per-stock engineering, followed by a single global cross section."""
from concurrent.futures import ProcessPoolExecutor
from contextlib import nullcontext
import json
import multiprocessing
from pathlib import Path

import numpy as np
import pandas as pd

from analysis.transformer_features import build_feature_panel
from analysis.transformer_utils import add_cross_sectional_features
from .dataset import dump, iter_bundle, sha

KEYS = ['股票代码', '日期', 'label', 'label_target_date']
NARROW = KEYS + ['涨跌幅', '成交量', '振幅', '收盘']


def memory():
    try:
        current = int(Path('/sys/fs/cgroup/memory.current').read_text())
        return f'container_GiB={current/2**30:.2f}'
    except (OSError, ValueError):
        import sys
        if sys.platform == 'linux':
            import resource
            return f'peak_RSS_GiB={resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/2**20:.2f}'
        return ''


def engineer(raw, config, columns, file):
    # The export never splits a stock across files. Discard all shard-local ranks.
    panel, _, _, _ = build_feature_panel(raw, config)
    tmp = file.with_suffix('.partial')
    panel[KEYS + columns].to_parquet(tmp, index=False, compression='zstd')
    tmp.replace(file)
    dump(file.with_suffix('.json'), dict(sha=sha(file), rows=len(raw)))


def shards(args, meta, config, columns):
    folder = args.out / 'features'
    folder.mkdir(exist_ok=True)
    paths, pending = [], []
    count = len(meta['parts'])
    workers = min(args.workers, count, 4)
    executor = (ProcessPoolExecutor(workers, mp_context=multiprocessing.get_context('spawn'))
                if workers > 1 else nullcontext())
    with executor as pool:
        for i, raw in enumerate(iter_bundle(args.data, meta)):
            file = folder / f'{i:05d}.parquet'
            paths.append(file)
            receipt = file.with_suffix('.json')
            if receipt.exists():
                if json.loads(receipt.read_text()) != dict(sha=sha(file), rows=len(raw)):
                    raise ValueError(f'Corrupt cached shard {i}')
                continue
            if pool:
                pending.append(pool.submit(engineer, raw, config, columns, file))
                if len(pending) >= workers:
                    pending.pop(0).result()
            else:
                engineer(raw, config, columns, file)
            print(f'Feature shards completed: {i+1-len(pending)}/{count}', memory(), flush=True)
        for future in pending:
            future.result()
    print(f'Verified all {count} shards; merging full-market ranks', memory(), flush=True)
    return paths


def panel_matrix(args, meta, config, columns):
    local = [c for c in columns if not c.startswith('cs_')]
    paths = shards(args, meta, config, local)
    rows = sum(part['rows'] for part in meta['parts'])
    matrix = np.memmap(args.out / 'raw.f64', mode='w+', dtype='float64', shape=(rows, len(columns)))
    narrow, pos = [], 0
    indices = [columns.index(c) for c in local]
    for path in paths:
        frame = pd.read_parquet(path)
        end = pos + len(frame)
        matrix[pos:end, indices] = frame[local].to_numpy()
        narrow.append(frame[NARROW].copy())
        pos = end
    panel = pd.concat(narrow, ignore_index=True)
    del narrow, frame
    if pos != rows or not panel['股票代码'].is_monotonic_increasing:
        raise ValueError('Expected original sorted export with complete stock histories')
    # Compute ranks only after every member of each session is present.
    panel = add_cross_sectional_features(panel)
    for j, name in enumerate(columns):
        if name.startswith('cs_'):
            matrix[:, j] = panel[name].to_numpy()
    matrix.flush()
    print('Global ranks ready:', rows, 'rows', memory(), flush=True)
    return panel[KEYS].copy(), matrix
