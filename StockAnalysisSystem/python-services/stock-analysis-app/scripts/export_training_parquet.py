"""Read one verified active MySQL publication. No migrations or network uploads."""
import argparse
from pathlib import Path
import sys

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cloud_training.dataset import write_bundle, sha
from database.feature_store_reader import (metadata_row, validate_metadata, validate_table,
                                           read_stock_snapshot, CANONICAL_TABLE, FEATURE_COLUMNS)
from tasks.source import SourceProvider, read_calendar


def export(engine, path, calendar=None, limit=None):
    cal = read_calendar(SourceProvider(engine, calendar.resolve() if calendar else None).calendar_path)
    with engine.connect().execution_options(isolation_level='REPEATABLE READ') as conn:
        with conn.begin():
            if conn.dialect.name == 'mysql':
                conn.exec_driver_sql('START TRANSACTION READ ONLY')
            meta = metadata_row(conn)
            if meta['state'] != 'READY':
                raise ValueError('Active publication is not READY')
            validate_metadata(meta)
            validate_table(conn, CANONICAL_TABLE, meta['build_id'])
            start, end = meta['source_start'], meta['source_cutoff']
            if not cal['start'] <= str(start) <= str(end) <= cal['end']:
                raise ValueError('Calendar does not cover publication')
            days = [r['cal_date'] for r in cal['rows']
                    if r['is_open'] and str(start) <= r['cal_date'] <= str(end)]
            index = {s['ts_code']: s for s in meta['source_manifest']['shards']}
            if len(index) != meta['stock_count'] or len(index) != len(meta['source_manifest']['shards']):
                raise ValueError('Inconsistent stock count')

            def batches():
                codes = sorted(index)[:limit]
                for i in range(0, len(codes), 64):
                    stocks = [read_stock_snapshot(conn, code, meta, start, end, evidence_index=index)
                              for code in codes[i:i+64]]
                    trad = pd.concat([s.frame for s in stocks], ignore_index=True)
                    trad = trad.astype({c: 'float64' for c in FEATURE_COLUMNS})
                    yield pd.concat([s.raw_prices for s in stocks], ignore_index=True), trad
                with engine.connect() as fresh:
                    active = metadata_row(fresh)
                    if active['build_id'] != meta['build_id'] or active['state'] != 'READY':
                        raise ValueError('Active publication changed during export')

            source = {k: str(meta[k]) for k in ('build_id', 'source_start', 'source_cutoff',
                                                 'code_sha256', 'columns_sha256', 'source_sha256')}
            write_bundle(path, batches(), days, source)
    print('Manifest SHA256:', sha(path / 'manifest.json'))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', required=True, type=Path)
    parser.add_argument('--calendar', type=Path)
    parser.add_argument('--limit', type=int)
    args = parser.parse_args()
    if args.limit is not None and args.limit < 10:
        parser.error('At least 10 stocks required')
    from database.db_connector import DatabaseConnector
    with DatabaseConnector(diagnostic=True) as db:
        export(db.engine, args.out, args.calendar, args.limit)
