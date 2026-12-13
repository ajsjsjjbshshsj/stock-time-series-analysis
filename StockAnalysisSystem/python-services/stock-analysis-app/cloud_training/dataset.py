"""Versioned data exchange and lazy single-session cross sections."""
import hashlib
import json
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

KEY = ['ts_code', 'trade_date']
PRICES = KEY + ['open', 'high', 'low', 'close', 'vol', 'amount']


def sha(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def dump(path, value):
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False), encoding='utf8')
    tmp.replace(path)


def check_keys(raw, traditional, days, seen):
    if not raw[KEY].equals(traditional[KEY]) or raw.empty or raw.duplicated(KEY).any():
        raise ValueError('Missing or duplicate feature keys')
    codes = raw.ts_code.unique().tolist()
    if seen.intersection(codes) or not pd.Series(codes).str.fullmatch(
            r'(?:(?:60|68)\d{4}\.SH|(?:0\d{5}|30\d{4})\.SZ)').all():
        raise ValueError('Repeated shard or non-A-share code')
    if not raw.trade_date.isin(days).all() or not np.isfinite(raw[PRICES[2:]].to_numpy(float)).all():
        raise ValueError('Invalid session or OHLCV')
    seen.update(codes)


def write_bundle(path, batches, days, source):
    path = Path(path)
    path.mkdir(parents=True, exist_ok=False)
    if not days or days != sorted(set(days)) or not source['source_start'] <= days[0] <= days[-1] <= source['source_cutoff']:
        raise ValueError('Invalid calendar')
    seen, parts, columns = set(), [], None
    for i, (raw, trad) in enumerate(batches):
        raw = raw[PRICES].copy()
        trad = trad.copy()
        for frame in (raw, trad):
            frame['trade_date'] = pd.to_datetime(frame.trade_date).dt.strftime('%Y-%m-%d')
            frame.sort_values(KEY, inplace=True, ignore_index=True)
        check_keys(raw, trad, days, seen)
        if columns is not None and columns != list(trad):
            raise ValueError('Feature order changed')
        columns = list(trad)
        part = dict(rows=len(raw))
        for name, frame in [('prices', raw), ('traditional', trad)]:
            file = path / f'{name}-{i:05d}.parquet'
            frame.to_parquet(file, index=False, compression='zstd', engine='pyarrow')
            part[name] = sha(file)
        parts.append(part)
        print(f'Exported {len(seen)} stocks', flush=True)
    if not parts:
        raise ValueError('Empty export')
    dump(path / 'manifest.json', dict(version=1, source=source, days=days, codes=sorted(seen),
                                      columns=columns, parts=parts))


def iter_bundle(path, meta):
    path = Path(path)
    if meta['version'] != 1 or not meta['parts'] or meta['days'] != sorted(set(meta['days'])):
        raise ValueError('Invalid export')
    seen = set()
    for i, part in enumerate(meta['parts']):
        pair = []
        for name, cols in [('prices', PRICES), ('traditional', meta['columns'])]:
            file = path / f'{name}-{i:05d}.parquet'
            if file.is_symlink() or sha(file) != part[name]:
                raise ValueError(f'Digest mismatch: {file.name}')
            if pq.ParquetFile(file).schema_arrow.names != cols:
                raise ValueError('Schema mismatch')
            frame = pd.read_parquet(file, columns=PRICES if name == 'prices' else KEY)
            if len(frame) != part['rows']:
                raise ValueError('Schema mismatch')
            pair.append(frame)
        check_keys(*pair, meta['days'], seen)
        yield pair[0]
    if sorted(seen) != meta['codes']:
        raise ValueError('Pool mismatch')


def load_bundle(path):
    meta = json.loads((Path(path) / 'manifest.json').read_text(encoding='utf8'))
    return pd.concat(iter_bundle(path, meta), ignore_index=True), meta


def split_masks(panel, val_start, test_start):
    v, t = pd.Timestamp(val_start), pd.Timestamp(test_start)
    if not v < t:
        raise ValueError('Expected validation before test')
    day, target = panel['日期'], panel.label_target_date
    mature = np.isfinite(panel.label) & target.notna() & (day < target)
    return mature & (target < v), mature & (day >= v) & (target < t), mature & (day >= t)


class Sessions:
    def __init__(self, panel, values, masks, length=60):
        self.values = values
        self.labels = panel.label.to_numpy(np.float32)
        self.offset = np.arange(1-length, 1)
        self.splits = []
        self.coverage = {}
        enough = panel.groupby('股票代码', sort=False).cumcount() >= length-1
        for name, mask in zip(('train', 'validation', 'test'), masks):
            groups = panel.loc[mask & enough, '日期'].groupby(panel['日期']).groups
            days = [idx.to_numpy() for idx in groups.values() if len(idx) >= 10]
            if not days:
                raise ValueError(f'No {name} sessions with >=10 eligible stocks')
            self.splits.append(days)
            self.coverage[name] = {str(d.date()): len(idx) for d, idx in groups.items()}

    def batch(self, ends):
        return self.values[ends[:, None] + self.offset], self.labels[ends]
