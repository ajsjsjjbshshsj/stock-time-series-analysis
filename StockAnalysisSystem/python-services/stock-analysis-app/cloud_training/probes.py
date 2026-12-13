"""Same three probe objectives and noise thresholds; no row subsampling."""
import json

import numpy as np
import pandas as pd

from data_processor.probe_rules import select_probe_features
from .dataset import dump, sha
from .streaming import memory


def augmented(path, matrix, ids, indices, rng, noise):
    result = np.memmap(path, mode='w+', dtype='float32', shape=(len(ids), len(indices)+noise))
    for i in range(0, len(ids), 8192):
        rows = ids[i:i+8192]
        block = result[i:i+len(rows)]
        block[:, :len(indices)] = matrix[np.ix_(rows, indices)]
        block[:, len(indices):] = rng.randn(len(rows), noise)
        if not np.isfinite(block).all():
            raise ValueError('Nonfinite probe input')
    result.flush()
    return result


def importance(train, valid, y, params):
    import lightgbm as lgb
    a = lgb.Dataset(train, y[:len(train)])
    b = lgb.Dataset(valid, y[len(train):], reference=a)
    model = lgb.train(params, a, valid_sets=[b], num_boost_round=200,
                      callbacks=[lgb.early_stopping(15, verbose=False), lgb.log_evaluation(0)])
    return model.feature_importance(importance_type='split')


def select(args, panel, matrix, mask, columns):
    from data_processor.probe_selection import generate_probe_labels, split_probe_data

    # Keep the exact same date ordering, label purge and within-day median.
    train, valid = split_probe_data(panel.loc[mask].assign(row_id=np.flatnonzero(mask)))
    both = pd.concat([train, valid], ignore_index=True)
    targets = generate_probe_labels(both)
    ids = both.row_id.to_numpy()
    split = len(train)
    del both, train, valid
    rng = np.random.RandomState(args.seed)
    current, log = columns.copy(), []
    noise = 10
    print(f'Probe rows: train={split}, validation={len(ids)-split}', memory(), flush=True)
    for iteration in range(1, args.probe_iters + 1):
        indices = [columns.index(k) for k in current]
        a = augmented(args.out / 'train.f32', matrix, ids[:split], indices, rng, noise)
        b = augmented(args.out / 'valid.f32', matrix, ids[split:], indices, rng, noise)
        scores = []
        for task, labels in zip(('cls', 'reg', 'dir'), targets):
            params = dict(seed=args.seed, num_leaves=31, learning_rate=.05,
                          objective='regression' if task == 'reg' else 'binary',
                          metric='rmse' if task == 'reg' else 'auc',
                          histogram_pool_size=512, verbosity=-1)
            print(f'Probe {iteration}/{args.probe_iters} {task}', memory(), flush=True)
            scores.append(importance(a, b, np.asarray(labels), params))
        del a, b
        selected, thresholds = select_probe_features(current, scores, noise)
        log.append(dict(iter=iteration, noise_th_cls=thresholds[0], noise_th_reg=thresholds[1],
                        noise_th_dir=thresholds[2], removed_count=len(current)-len(selected),
                        remaining_count=len(selected)))
        if not selected:
            raise ValueError('Probe selected no features')
        current = selected
    return dict(selected_features=current, log_records=log)


def resolve_probe(args, panel, matrix, mask, columns, saved):
    if saved:
        return saved['state']['probe']
    if args.no_probe:
        return dict(selected_features=columns, log_records=[])
    cache = args.out / 'probe.json'
    receipt = args.out / 'probe.sha.json'
    if receipt.exists():
        if json.loads(receipt.read_text()) != sha(cache):
            raise ValueError('Corrupt probe cache')
        return json.loads(cache.read_text())
    result = select(args, panel, matrix, mask, columns)
    dump(cache, result)
    dump(receipt, sha(cache))
    return result
