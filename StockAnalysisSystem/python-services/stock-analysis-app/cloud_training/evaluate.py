"""Evaluate complete day cross sections and verify a trusted downloaded bundle."""
import argparse
import json
from pathlib import Path

import numpy as np
import torch
from scipy.stats import rankdata

from analysis.transformer_model import MultiHeadStockTransformer
from analysis.transformer_scoring import adjust_scores
from .dataset import sha


@torch.no_grad()
def scores(model, values):
    model.eval()
    x = torch.from_numpy(values).unsqueeze(0).to(next(model.parameters()).device)
    outputs = model(x, return_all_heads=True)
    heads = [outputs[k][0].float().cpu().numpy() for k in
             ('ranking', 'regression', 'classification', 'direction')]
    return adjust_scores(*heads, policy=model.config['score_adjustment_policy'])[0]


def evaluate(model, dataset, days):
    correlations, top = [], []
    for ends in days:
        values, labels = dataset.batch(ends)
        pred = scores(model, values)
        if np.ptp(labels) and np.ptp(pred):
            correlations.append(float(np.corrcoef(rankdata(pred), rankdata(labels))[0, 1]))
        top.append(float(labels[np.argsort(-pred, kind='stable')[:5]].mean()))
    if not correlations:
        raise ValueError('Undefined RankIC on every session')
    return dict(days=len(days), defined_days=len(correlations), rank_ic=float(np.mean(correlations)),
                top5_mean_label=float(np.mean(top)))


def verify(folder):
    folder = Path(folder)
    files = json.loads((folder / 'checksums.json').read_text(encoding='utf8'))
    required = {'best.pt', 'best_preprocessing.json', 'best_scaler.pkl', 'report.json',
                'reference.npz', 'probe_selection.json', 'coverage.json'}
    if set(files) != required or any(sha(folder / k) != v for k, v in files.items()):
        raise ValueError('Inference package is incomplete or corrupted')
    meta = json.loads((folder / 'best_preprocessing.json').read_text(encoding='utf8'))
    config = dict(meta['config'], score_adjustment_policy=meta['score_adjustment_policy'])
    model = MultiHeadStockTransformer(len(meta['selected_features']), config, len(meta['stockid2idx']))
    model.load_state_dict(torch.load(folder / 'best.pt', map_location='cpu', weights_only=True))
    with np.load(folder / 'reference.npz', allow_pickle=False) as ref:
        np.testing.assert_allclose(scores(model, ref['values']), ref['scores'], atol=1e-5, rtol=1e-4)
    return True


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('folder', type=Path)
    args = parser.parse_args()
    verify(args.folder)
    print('CPU reload OK')
    print((args.folder / 'report.json').read_text(encoding='utf8'))
