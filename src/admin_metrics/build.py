import json
import os
from pathlib import Path
import re
import shutil
import tempfile
from datetime import timedelta

import duckdb
import pyarrow as pa

from . import __version__
from .storage import atomic, encoded, sha
from .analysis import stamp
from .rules import schedule_cron
from .panorama import presentation
from .health import outcome

HERE = Path(__file__).parent
SCHEMA = pa.schema([(k, pa.string()) for k in ('run_id', 'entity_id', 'observed_at', 'day', 'reporter_id', 'reporter', 'endpoint', 'path', 'family')]
                   + [(k, pa.int64()) for k in ('calls', 'errors', 'rejections', 'mean_ms')]
                   + [(k, pa.float64()) for k in ('error_pct', 'rejection_pct', 'uptime')]
                   + [('source_complete', pa.bool_()), ('fresh', pa.bool_())])
MART_TABLES = ('current_rows', 'observations', 'report_summary', 'family_summary', 'observation_trends')


def rows(db, query):
    result = db.execute(query)
    names = [c[0] for c in result.description]
    return [dict(zip(names, row)) for row in result.fetchall()]


def build(state, root, output, rules, reporters):
    root, output = Path(root), Path(output)
    root.mkdir(parents=True, exist_ok=True)
    output.mkdir(parents=True, exist_ok=True)
    run = state['runs'][-1] if state['runs'] else {'run_id': '', 'observed_at': None, 'reports': []}
    latest = [{**r, 'fresh': r['run_id'] == run['run_id']} for r in state['latest_rows']]
    db_path = root / 'warehouse.duckdb'
    with tempfile.TemporaryDirectory(dir=root, prefix='.gold-stage-') as gold_tmp:
        gold_stage = Path(gold_tmp)
        staged_db = gold_stage / 'warehouse.duckdb'
        db = duckdb.connect(str(staged_db))
        try:
            db.execute("SET memory_limit='1GB'; SET threads=2")
            for name, data in [('current_rows', latest), ('observations', state['observations'])]:
                table = pa.Table.from_pylist(data, schema=SCHEMA)
                db.register('incoming', table)
                db.execute(f'CREATE TABLE {name} AS SELECT * FROM incoming')
            db.execute((HERE / 'marts.sql').read_text(encoding='utf-8'))
            payload = {name: rows(db, f'SELECT * FROM {name}') for name in ('report_summary', 'family_summary', 'observation_trends')}
            for name in MART_TABLES:
                path = str(gold_stage / (name + '.parquet')).replace("'", "''")
                db.execute(f"COPY {name} TO '{path}' (FORMAT PARQUET, COMPRESSION ZSTD)")
        finally:
            db.close()
        for name in MART_TABLES:
            os.replace(gold_stage / (name + '.parquet'), root / (name + '.parquet'))
        os.replace(staged_db, db_path)
        db_path.with_name(db_path.name + '.wal').unlink(missing_ok=True)
    # The previousDays arrays remain separate from our measured observation series.
    window_end = max(stamp(r['observed_at']) for r in (run, *run['reports']))
    window_start = window_end - timedelta(days=rules['dashboard_history_days'])
    visible_runs = [{**r, 'reports': [{**report, 'data_status': outcome(report), 'usable': outcome(report) == 'valid'}
                                     for report in r['reports']]}
                    for r in state['runs'] if stamp(r['observed_at']) >= window_start]
    visible_ids = {r['run_id'] for r in visible_runs}
    observations = [r for r in state['observations'] if r['run_id'] in visible_ids]
    payload['observation_trends'] = [r for r in payload['observation_trends'] if r['run_id'] in visible_ids]
    history = []
    for row in latest:
        for i, calls in enumerate(row['previous']['calls'][:rules['dashboard_history_days']]):
            def value(key):
                return row['previous'][key][i] if i < len(row['previous'][key]) else None
            history.append({'entity_id': row['entity_id'], 'reporter_id': row['reporter_id'], 'position': i + 1,
                            'calls': calls, 'errors': value('errors'), 'rejections': value('rejections'), 'mean_ms': value('mean_ms')})
    names = {r['id']: r['label'] for r in reporters}
    entities = {r['entity_id']: r['reporter_id'] for r in (*state['observations'], *state['latest_rows'])}
    old_names = {r['label']: r['id'] for cycle in state['runs'] for r in cycle['reports']}
    incidents = []
    for item in state['incidents']:
        if item['status'] == 'resolved':
            resolved_at = stamp(item.get('resolved_at'))
            if resolved_at is not None and resolved_at < window_start:
                continue
        identity = (item.get('reporter_id') or entities.get(item['entity_id'])
                    or (item['entity_id'][7:] if item['entity_id'].startswith('source:') else None)
                    or old_names.get(item['reporter']))
        incidents.append({**item, 'reporter_id': identity, 'reporter': names.get(identity, item['reporter'])})
    payload.update(meta={'version': __version__, 'run_id': run['run_id'], 'observed_at': run['observed_at'],
                         'history_days': rules['retention_days'], 'dashboard_history_days': rules['dashboard_history_days'],
                         'history_window_start': window_start.isoformat(timespec='seconds'),
                         'history_window_end': window_end.isoformat(timespec='seconds'),
                         'retained_runs': len(state['runs']), 'retained_observations': len(state['observations']),
                         'history_first_observed_at': state['runs'][0]['observed_at'],
                         'schedule': schedule_cron(rules) + ' UTC',
                         'partial_day': True, 'stale_after_hours': rules['stale_after_hours']},
                   latest=latest, runs=visible_runs, incidents=incidents, reported_history=history,
                   rules=rules, reporters=reporters)
    context = presentation(state, reporters)
    payload['panoramas'] = context['snapshots']
    payload['collection_health'] = context['health']
    # Full observation points for endpoint drill-down, not repeated daily sums.
    payload['points'] = [{k: r.get(k) for k in ('entity_id', 'observed_at', 'day', 'calls', 'errors', 'error_pct', 'mean_ms', 'source_complete', 'interval_state', 'interval_error_pct')}
                         for r in observations]
    from .documentation import generate
    with tempfile.TemporaryDirectory(dir=output.parent, prefix='.admin-stage-') as temporary:
        stage_root = Path(temporary)
        stage = stage_root / 'assets'
        stage.mkdir()
        for asset in ('app.js', 'styles.css'):
            shutil.copyfile(HERE / 'web' / asset, stage / asset)
        raw = encoded(payload)
        atomic(stage / 'data.js', b'window.ADMIN_DATA=' + raw + b';\n')
        manual_stage = stage_root / 'documentacao.html'
        generate(payload, manual_stage, db_path)
        digest_input = b''.join(
            f'{p.name}:{len(data)}\n'.encode() + data
            for p in sorted(stage.iterdir())
            for data in (p.read_bytes(),)
        )
        asset_id = sha(digest_input)[:20]
        destination = output / 'assets' / asset_id
        destination.parent.mkdir(exist_ok=True)
        if not destination.exists():
            stage.rename(destination)
        html = (HERE / 'web' / 'index.html').read_text(encoding='utf-8')
        for asset in ('app.js', 'styles.css', 'data.js'):
            html = html.replace('"' + asset + '"', '"assets/' + asset_id + '/' + asset + '"')
        atomic(output / 'documentacao.html', manual_stage.read_bytes())
        atomic(output / 'dashboard.json', raw)
        atomic(output / '.nojekyll', b'')
        atomic(output / 'index.html', html.encode())
        # The v2 full and summary manuals are maintained outside the generated
        # app manual. Publish them alongside the dashboard without coupling
        # their build to the runtime site.
        docs_v2 = HERE.parents[1] / 'docs_v2'
        for name in ('documentacao-v2.html', 'documentacao-v2-resumida.html'):
            manual = docs_v2 / name
            if manual.is_file():
                atomic(output / 'docs_v2' / name, manual.read_bytes())
        # Assets are content-addressed; old builds are no longer referenced by
        # the entry page and can be removed locally without touching the current.
        assets_root = output / 'assets'
        if assets_root.is_dir():
            for path in assets_root.iterdir():
                if (path.is_dir() and path.name != asset_id
                        and re.fullmatch(r'[0-9a-f]{20}', path.name)):
                    shutil.rmtree(path, ignore_errors=True)
    return payload
