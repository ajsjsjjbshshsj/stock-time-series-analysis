"""Build causal features once; cache raw units only, never split-adjusted labels."""
import hashlib
import json

import numpy as np
import pandas as pd
from sklearn.preprocessing import StandardScaler

from analysis.transformer_features import feature_columns
from .streaming import memory, panel_matrix
from .probes import resolve_probe
from .dataset import Sessions, split_masks


def prepare(args, config, identity, saved):
    meta = json.loads((args.data / 'manifest.json').read_text(encoding='utf8'))
    mapping = {code: i for i, code in enumerate(meta['codes'])}
    config['feature_start_date'] = meta['source']['source_start']
    columns = feature_columns(config['feature_num'])
    panel, matrix = panel_matrix(args, meta, config, columns)
    starts = panel.groupby('股票代码')['日期'].min().to_dict()
    masks = split_masks(panel, args.val_start, args.test_start)
    probe = resolve_probe(args, panel, matrix, masks[0], columns, saved)
    selected = probe['selected_features']
    if not selected or len(set(selected)) != len(selected) or not set(selected) <= set(columns):
        raise ValueError('No valid probe selection; inspect training dates and input data')
    print('Fitting scaler on training rows only', memory(), flush=True)
    scaler = StandardScaler()
    use = masks[0].to_numpy()
    size = 16384
    for i in range(0, len(panel), size):
        rows = matrix[i:i+size][use[i:i+size]]
        if len(rows):
            scaler.partial_fit(pd.DataFrame(rows, columns=columns))
    values = np.memmap(args.out / 'standardized.f32', mode='w+', dtype='float32',
                       shape=(len(panel), len(selected)))
    indices = [columns.index(k) for k in selected]
    for i in range(0, len(panel), size):
        block = scaler.transform(pd.DataFrame(matrix[i:i+size], columns=columns))
        dest = values[i:i+len(block)]
        dest[:] = block[:, indices]
        if not np.isfinite(dest).all():
            raise ValueError('Non-finite standardized inputs')
    values.flush()
    del matrix
    sessions = Sessions(panel, values, masks, config['sequence_length'])
    fingerprint = hashlib.sha256(memoryview(values).cast('B'))
    fingerprint.update(sessions.labels.tobytes())
    fingerprint.update(json.dumps(sessions.coverage, sort_keys=True).encode())
    proof = fingerprint.hexdigest()
    if saved and saved['state']['proof'] != proof:
        raise ValueError('Reconstructed features differ from checkpoint')
    return sessions, scaler, columns, mapping, starts, probe, proof
