"""Offline one-day-per-update Transformer ranking on a single AMD device."""
import argparse
import hashlib
import json
import random
import time
from pathlib import Path

import numpy as np
import torch

from analysis.transformer_config import TRANSFORMER_CONFIG
from analysis.transformer_features import save_model_preprocessing, MODEL_CONFIG_KEYS
from analysis.transformer_model import MultiHeadStockTransformer
from analysis.transformer_trainer import MultiTaskRankingLoss, WeightedRankingLoss
from . import checkpoint
from .dataset import dump, sha
from .evaluate import evaluate, scores, verify
from .prepare import prepare
from .streaming import memory


def parse(argv):
    p = argparse.ArgumentParser(description=__doc__)
    for key in ('data', 'out'):
        p.add_argument('--' + key, required=True, type=Path)
    p.add_argument('--device', choices=['rocm', 'cpu'], default='rocm')
    p.add_argument('--precision', choices=['auto', 'bf16', 'fp32'], default='auto')
    for name, default in [('epochs', 50), ('patience', 8), ('workers', 1), ('probe-iters', 1),
                          ('seed', 42), ('save-seconds', 600), ('stop-after', None)]:
        p.add_argument('--' + name, type=int, default=default)
    p.add_argument('--val-start')
    p.add_argument('--test-start')
    p.add_argument('--no-probe', action='store_true')
    p.add_argument('--resume', action='store_true')
    p.add_argument('--prepare-only', action='store_true')
    p.add_argument('--expect-stocks', type=int)
    args = p.parse_args(argv)
    if any(type(v) is int and v < 1 for v in vars(args).values()):
        p.error('Counts must be positive')
    return args


def device_for(args):
    if args.device == 'cpu':
        if args.precision == 'bf16':
            raise ValueError('CPU smoke uses fp32')
        torch.set_num_threads(2)
        args.precision = 'fp32'
        return torch.device('cpu')
    if not torch.version.hip or not torch.cuda.is_available():
        raise RuntimeError('ROCm PyTorch + AMD GPU required. Only use --device cpu for smoke tests.')
    print(torch.cuda.get_device_name(), 'HIP', torch.version.hip, flush=True)
    if args.precision != 'fp32':
        try:
            x = torch.ones((32, 32), device='cuda', dtype=torch.bfloat16)
            if (x @ x)[0, 0].item() != 32:
                raise RuntimeError('BF16 GEMM failed')
            args.precision = 'bf16'
        except RuntimeError:
            if args.precision == 'bf16':
                raise
            print('BF16 unavailable; using FP32', flush=True)
            args.precision = 'fp32'
    torch.cuda.reset_peak_memory_stats()
    return torch.device('cuda')


def binding(args, config):
    meta = json.loads((args.data / 'manifest.json').read_text(encoding='utf8'))
    days = meta['days']
    if args.expect_stocks and len(meta['codes']) != args.expect_stocks:
        raise ValueError(f"Expected {args.expect_stocks} stocks, found {len(meta['codes'])}")
    args.val_start = args.val_start or days[int(len(days)*.8)]
    args.test_start = args.test_start or days[int(len(days)*.9)]
    if not days[0] < args.val_start < args.test_start <= days[-1]:
        raise ValueError('Invalid validation/test dates')
    params = {k: v for k, v in vars(args).items()
              if k not in ('data', 'out', 'resume', 'stop_after', 'workers', 'save_seconds',
                           'prepare_only', 'expect_stocks')}
    root = Path(__file__).resolve().parents[1]
    paths = [root / 'cloud_training' / (name + '.py') for name in
             ('checkpoint', 'dataset', 'train_transformer', 'prepare', 'evaluate', 'streaming', 'probes')]
    paths += [root / (name + '.py') for name in (
        'analysis/transformer_model', 'analysis/transformer_trainer', 'analysis/transformer_utils',
        'analysis/transformer_features', 'analysis/transformer_scoring', 'data_processor/probe_selection',
        'data_processor/probe_rules', 'data_processor/adjusted_market_panel')]
    code = {p.name: hashlib.sha256(p.read_text(encoding='utf8').encode()).hexdigest() for p in paths}
    return dict(params=params, config=config.copy(), manifest=sha(args.data / 'manifest.json'),
                source=meta['source'], code=code, torch=str(torch.__version__), hip=torch.version.hip)


def update(model, optimizer, loss_fn, batch, device, amp):
    values, labels = batch
    x = torch.from_numpy(values).unsqueeze(0).to(device)
    y = torch.from_numpy(labels).unsqueeze(0).to(device)
    optimizer.zero_grad(set_to_none=True)
    with torch.autocast(device.type, dtype=torch.bfloat16, enabled=amp):
        outputs = model(x, return_all_heads=True)
    outputs = {key: value.float() for key, value in outputs.items()}
    loss = loss_fn(outputs, y, torch.ones_like(y), (y > float(np.median(labels))).float(),
                   (y > 0).float())[0]
    if not torch.isfinite(loss):
        raise ValueError('Non-finite loss')
    loss.backward()
    torch.nn.utils.clip_grad_norm_(model.parameters(), 5., error_if_nonfinite=True)
    optimizer.step()


def day_order(days, epoch):
    order = np.random.permutation(len(days)).tolist()
    if epoch == 0:
        biggest = max(range(len(days)), key=lambda i: len(days[i]))
        index = order.index(biggest)
        order[0], order[index] = order[index], order[0]
    return order


def train(args, dataset, model, state, optimizer, scheduler, device):
    criterion = MultiTaskRankingLoss(WeightedRankingLoss())
    train_days, val_days, _ = dataset.splits
    last = time.monotonic()
    while state['epoch'] < args.epochs and state['stale'] < args.patience:
        model.train()
        if not state['order']:
            state['order'] = day_order(train_days, state['epoch'])
        for i in range(state['cursor'], len(train_days)):
            start = time.monotonic()
            ends = train_days[state['order'][i]]
            update(model, optimizer, criterion, dataset.batch(ends), device, args.precision == 'bf16')
            state['step'] += 1
            state['cursor'] = i+1
            pause = args.stop_after is not None and state['step'] >= args.stop_after
            if state['step'] == 1 or state['step'] % 50 == 0:
                peak = torch.cuda.max_memory_allocated()/2**30 if device.type == 'cuda' else 0
                print(f"epoch={state['epoch']+1} day={i+1}/{len(train_days)} stocks={len(ends)} "
                      f"step_s={time.monotonic()-start:.3f} peak_GiB={peak:.2f}", memory(), flush=True)
            if pause or state['step'] == 1 or time.monotonic()-last >= args.save_seconds:
                checkpoint.save(args.out, state, model, optimizer, scheduler)
                if state['step'] == 1:
                    dump(args.out / 'started.json', True)
                last = time.monotonic()
            if pause:
                print('Paused after committed update', state['step'], flush=True)
                return False
        metrics = evaluate(model, dataset, val_days)
        scheduler.step(metrics['rank_ic'])
        state['history'].append(metrics)
        state.update(epoch=state['epoch']+1, cursor=0, order=[])
        if metrics['rank_ic'] > state['best']:
            state.update(best=metrics['rank_ic'], best_epoch=state['epoch'], stale=0,
                         weights={k: v.detach().cpu().clone() for k, v in model.state_dict().items()})
        else:
            state['stale'] += 1
        checkpoint.save(args.out, state, model, optimizer, scheduler)
        last = time.monotonic()
        print('Validation', state['epoch'], metrics, flush=True)
    return True


def main(argv=None):
    args = parse(argv)
    started = time.monotonic()
    device = device_for(args)
    config = {k: TRANSFORMER_CONFIG[k] for k in MODEL_CONFIG_KEYS}
    config['score_adjustment_policy'] = 'nonnegative_variance'
    identity = binding(args, config)
    latest = args.out / 'latest.pt'
    saved = checkpoint.read(latest, identity) if args.resume and latest.exists() else None
    receipt = args.out / 'preparation.json'
    if args.resume and receipt.exists():
        if json.loads(receipt.read_text(encoding='utf8')) != identity:
            raise ValueError('Preparation inputs or settings changed; use a new output folder')
    elif args.resume and (not saved or (args.out / 'features').exists()):
        raise ValueError('Missing preparation identity or checkpoint')
    if args.resume and not saved and any((args.out / k).exists() for k in ('previous.pt','inference','started.json')):
        raise ValueError('Training checkpoint missing; explicitly restore a trusted copy')
    args.out.mkdir(parents=True, exist_ok=args.resume)
    if not receipt.exists():
        dump(receipt, identity)
    random.seed(args.seed)
    np.random.seed(args.seed)
    torch.manual_seed(args.seed)
    dataset, scaler, columns, mapping, starts, probe, proof = prepare(args, config, identity, saved)
    selected = probe['selected_features']
    print('Prepared:', len(selected), 'features; days:', [len(s) for s in dataset.splits],
          'precision:', args.precision, 'seconds:', round(time.monotonic()-started, 2), flush=True)
    if args.prepare_only:
        print('Preparation complete; continue with --resume', memory(), flush=True)
        return
    model = MultiHeadStockTransformer(len(selected), config, len(mapping)).to(device)
    optimizer = torch.optim.AdamW(model.parameters(), lr=TRANSFORMER_CONFIG['learning_rate'])
    scheduler = torch.optim.lr_scheduler.ReduceLROnPlateau(optimizer, mode='max', patience=3)
    if saved:
        state = checkpoint.restore(saved, model, optimizer, scheduler)
    else:
        state = dict(identity=identity, proof=proof, probe=probe, epoch=0, step=0, cursor=0,
                     order=[], history=[], best=-2., stale=0)
    if not train(args, dataset, model, state, optimizer, scheduler, device):
        return
    model.load_state_dict(state['weights'])
    metrics = evaluate(model, dataset, dataset.splits[2])
    folder = args.out / 'inference'
    folder.mkdir(exist_ok=True)
    path = folder / 'best.pt'
    torch.save(state['weights'], path)
    save_model_preprocessing(path, scaler, columns, selected, mapping, config,
                             config['feature_start_date'], starts)
    sample, _ = dataset.batch(dataset.splits[2][0][:16])
    np.savez(folder / 'reference.npz', values=sample, scores=scores(model.cpu(), sample))
    dump(folder / 'probe_selection.json', probe)
    dump(folder / 'coverage.json', dataset.coverage)
    dump(folder / 'report.json', dict(identity=identity, best_epoch=state['best_epoch'],
                                     validation=state['history'], test=metrics, stocks=len(mapping),
                                     features=len(selected), steps=state['step']))
    dump(folder / 'checksums.json', {p.name: sha(p) for p in folder.iterdir() if p.name != 'checksums.json'})
    verify(folder)
    print('CPU reload OK; test:', metrics, flush=True)


if __name__ == '__main__':
    # Feature pool processes must not inherit an initialized HIP runtime.
    import multiprocessing
    multiprocessing.freeze_support()
    main()
