"""Build causal features once; cache raw units only, never split-adjusted labels."""
import hashlib
import json

import numpy as np
import pandas as pd
from sklearn.preprocessing import StandardScaler

from analysis.transformer_features import build_feature_panel, feature_columns
from .dataset import Sessions, dump, load_bundle, sha, split_masks


def prepare(args, config, identity, saved):
    raw, meta = load_bundle(args.data)
    mapping = {code: i for i, code in enumerate(meta['codes'])}
    starts = raw.groupby('ts_code').trade_date.min().to_dict()
    config['feature_start_date'] = meta['source']['source_start']
    columns = feature_columns(config['feature_num'])
    cache = args.out / 'panel.parquet'
    receipt = args.out / 'panel.json'
    if args.resume and cache.exists() and receipt.exists():
        if json.loads(receipt.read_text()) != dict(identity=identity, sha=sha(cache)):
            raise ValueError('Stale panel cache; move panel.json and panel.parquet away')
        panel = pd.read_parquet(cache)
    else:
        print('Building full-history features:', len(mapping), 'stocks', flush=True)
        panel, _, _, _ = build_feature_panel(raw, config, mapping,
                                             use_parallel=args.workers > 1, n_workers=args.workers)
        panel = panel[['股票代码', '日期', 'label', 'label_target_date', *columns]].copy()
        panel.to_parquet(cache, index=False, compression='zstd')
        dump(receipt, dict(identity=identity, sha=sha(cache)))
    del raw
    masks = split_masks(panel, args.val_start, args.test_start)
    train = panel.loc[masks[0]]
    scaler = StandardScaler().fit(train[columns])
    if saved:
        probe = saved['state']['probe']
    else:
        selected, log = columns, []
        if not args.no_probe:
            from data_processor.probe_selection import probe_feature_selection
            print('Selecting features on training dates only', flush=True)
            selected, log = probe_feature_selection(train, columns, n_iter=args.probe_iters, seed=args.seed)
        probe = dict(selected_features=selected, log_records=log)
    del train
    selected = probe['selected_features']
    if not selected or len(set(selected)) != len(selected) or not set(selected) <= set(columns):
        raise ValueError('No valid probe selection; inspect training dates and input data')
    values = np.empty((len(panel), len(selected)), dtype=np.float32)
    indices = [columns.index(k) for k in selected]
    for i in range(0, len(panel), 65536):
        block = scaler.transform(panel.iloc[i:i+65536][columns])
        values[i:i+len(block)] = block[:, indices]
    if not np.isfinite(values).all():
        raise ValueError('Non-finite standardized inputs')
    sessions = Sessions(panel, values, masks, config['sequence_length'])
    fingerprint = hashlib.sha256(memoryview(values).cast('B'))
    fingerprint.update(sessions.labels.tobytes())
    fingerprint.update(json.dumps(sessions.coverage, sort_keys=True).encode())
    proof = fingerprint.hexdigest()
    if saved and saved['state']['proof'] != proof:
        raise ValueError('Reconstructed features differ from checkpoint')
    return sessions, scaler, columns, mapping, starts, probe, proof
