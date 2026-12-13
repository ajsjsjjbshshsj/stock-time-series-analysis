"""Single writer. Only resume trusted local snapshots with matching inputs."""
import hashlib
import io
import os
import random
import shutil

import numpy as np
import torch


def save(out, state, model, optimizer, scheduler):
    npstate = np.random.get_state()
    rng = (random.getstate(), (npstate[0], npstate[1].tolist(), *npstate[2:]),
           torch.get_rng_state(), torch.cuda.get_rng_state_all() if next(model.parameters()).is_cuda else [])
    payload = io.BytesIO()
    torch.save(dict(state=state, model=model.state_dict(), optimizer=optimizer.state_dict(),
                    scheduler=scheduler.state_dict(), rng=rng), payload)
    raw = payload.getbuffer()
    tmp, latest = out / 'writing.tmp', out / 'latest.pt'
    with tmp.open('wb') as f:
        f.write(hashlib.sha256(raw).digest())
        f.write(raw)
        f.flush()
        os.fsync(f.fileno())
    if latest.exists():
        backup = out / 'previous.tmp'
        shutil.copyfile(latest, backup)
        backup.replace(out / 'previous.pt')
    tmp.replace(latest)


def read(path, identity):
    raw = path.read_bytes()
    if hashlib.sha256(raw[32:]).digest() != raw[:32]:
        raise ValueError('Corrupt checkpoint; restore the previous saved copy')
    saved = torch.load(io.BytesIO(raw[32:]), map_location='cpu', weights_only=True)
    if saved['state']['identity'] != identity:
        raise ValueError('Dataset, code, device or training parameters changed')
    return saved


def restore(saved, model, optimizer, scheduler):
    model.load_state_dict(saved['model'])
    optimizer.load_state_dict(saved['optimizer'])
    scheduler.load_state_dict(saved['scheduler'])
    python, numpy, cpu, gpu = saved['rng']
    random.setstate(python)
    np.random.set_state(numpy)
    torch.set_rng_state(cpu)
    if gpu:
        torch.cuda.set_rng_state_all(gpu)
    return saved['state']
