"""Create the offline runtime using only named code files. Never package a checkout."""
import argparse
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED

from .dataset import sha

FILES = {
    'analysis': ['transformer_config', 'transformer_features', 'transformer_model',
                 'transformer_scoring', 'transformer_trainer', 'transformer_utils', 'training_control'],
    'data_processor': ['adjusted_market_panel', 'probe_selection', 'probe_rules'],
    'cloud_training': ['checkpoint', 'dataset', 'prepare', 'train_transformer', 'evaluate',
                       'streaming', 'probes'],
}


def pack(out):
    root = Path(__file__).resolve().parents[1]
    with ZipFile(out, 'x', compression=ZIP_DEFLATED) as archive:
        for folder, modules in FILES.items():
            archive.writestr(folder + '/__init__.py', '')
            for module in modules:
                name = f'{folder}/{module}.py'
                archive.write(root / name, name)
        for name in ('README.md', 'requirements.txt', 'modelscope.ipynb'):
            archive.write(root / 'cloud_training' / name, 'cloud_training/' + name)
        archive.writestr('config/__init__.py', '')
        archive.writestr('config/logging_config.py', 'from logging import getLogger as get_logger\n')
    print('Code SHA256:', sha(out))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('output', type=Path)
    pack(parser.parse_args().output)
