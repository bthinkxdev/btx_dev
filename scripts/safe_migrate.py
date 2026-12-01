"""Run the pending migrations and prove that existing data was not harmed (SQLite).

    python scripts/safe_migrate.py            # trial on a copy: the real database is only read
    python scripts/safe_migrate.py --apply    # trial first, then the real database, then check it again

A backup is saved in ~/db-backups on every run. Afterwards every row that existed before is compared, value by value,
with the result. Anything not listed below as intended counts as a problem. Stop the app and its cron jobs before --apply,
otherwise their own writes show up as differences.
"""
import json
import os
import sqlite3
import subprocess
import sys
from collections import Counter
from contextlib import closing
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Renamed in place by crm 0023 and 0025: the same rows under a new name.
TABLES = {'crm_imagesubmission': 'crm_requirement', 'crm_imageasset': 'crm_worktask', 'crm_imageversion': 'crm_workversion',
          'crm_imageevent': 'crm_workevent', 'crm_imagevoice': 'crm_workvoice'}
COLUMNS = {
    'crm_worktask': {'submission_id': 'requirement_id', 'editor_id': 'assignee_id'},
    'crm_workversion': {'asset_id': 'task_id'},
    'crm_workevent': {'submission_id': 'requirement_id', 'asset_id': 'task_id'},
    'crm_workvoice': {'submission_id': 'requirement_id', 'asset_id': 'task_id'},
}
# Settings of the Diwali website theme, removed with the theme itself (pages 0015).
DIWALI = {'diwali_enabled', 'diwali_ends_on', 'diwali_date', 'diwali_glitter_enabled', 'diwali_crackers_enabled'}
SERVICE_ACCOUNT = 'business_manager_ai'


def copy(source, target):
    with closing(sqlite3.connect(source)) as src, closing(sqlite3.connect(target)) as dst:
        src.backup(dst)
    os.chmod(target, 0o600)


def schema(db, kind):
    return {r[0] for r in db.execute('SELECT name FROM sqlite_master WHERE type = ?', (kind,))}


def columns(db, table):
    """Column names, and the ones that identify a row."""
    info = db.execute(f'PRAGMA table_info("{table}")').fetchall()
    keys = [r[1] for r in sorted(info, key=lambda r: r[5]) if r[5]]
    return [r[1] for r in info], keys or ['rowid']


def rows(db, table, keys, wanted):
    select = ', '.join(f'"{c}"' if c != 'rowid' else c for c in list(keys) + wanted)
    return {r[:len(keys)]: dict(zip(wanted, r[len(keys):])) for r in db.execute(f'SELECT {select} FROM "{table}"')}


def renamed_role(column, value):
    """What crm 0023 turns an old role value into."""
    if column == 'home':
        return 'crm:studio_' + value[len('crm:image_'):] if value.startswith('crm:image_') else value
    grants = json.loads(value or '{}')
    if 'images' in grants:
        grants.setdefault('studio', grants['images'])
        del grants['images']
    return grants


def intended(table, column, before, after, key, service_profiles):
    if table == 'crm_role' and column == 'home':
        return 'photo role pages now point to the studio' if after == renamed_role(column, before) else ''
    if table == 'crm_role' and column == 'grants':
        return 'photo permission renamed to studio' if json.loads(after) == renamed_role(column, before) else ''
    if table == 'crm_workevent' and column == 'kind' and (before, after) == ('image_added', 'task_added'):
        return 'timeline wording image -> task'
    if table == 'django_content_type' and column == 'model' and 'crm_' + before in TABLES and TABLES['crm_' + before] == 'crm_' + after:
        return 'internal model names follow the renamed tables'
    if table == 'crm_account' and column == 'parent_id' and before is None:
        return 'default bank accounts placed under "Bank accounts"'
    if table == 'crm_userprofile' and key in service_profiles and column in ('updated_at', 'version'):
        return 'AI service account refreshed'
    return ''


def compare(before_path, after_path):
    problems, notes = [], Counter()
    with closing(sqlite3.connect(before_path)) as old, closing(sqlite3.connect(after_path)) as new:
        old_tables, new_tables = schema(old, 'table'), schema(new, 'table')
        service_profiles = set()
        if 'crm_userprofile' in new_tables:
            service_profiles = {(r[0],) for r in new.execute(
                'SELECT p.id FROM crm_userprofile p JOIN auth_user u ON u.id = p.user_id WHERE u.username = ?', (SERVICE_ACCOUNT,))}
        checked = 0
        for table in sorted(old_tables - {'django_migrations', 'sqlite_sequence'}):
            target = TABLES.get(table, table) if table not in new_tables else table
            old_columns, keys = columns(old, table)
            if target not in new_tables:
                if old.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]:
                    problems.append(f'table {table} is gone')
                continue
            new_columns, _ = columns(new, target)
            names = {c: (c if c in new_columns else COLUMNS.get(target, {}).get(c)) for c in old_columns}
            new_keys = [names.get(k) or k for k in keys]
            was = rows(old, table, keys, old_columns)
            now = rows(new, target, new_keys, [n for n in names.values() if n])
            checked += len(was)
            missing = [k for k in was if k not in now]
            if missing:
                problems.append(f'{target}: {len(missing)} row(s) missing, ids {[k[0] for k in missing[:10]]}')
            for column, new_name in names.items():
                if new_name:
                    for key, row in was.items():
                        if key in now and row[column] != now[key][new_name]:
                            why = intended(target, new_name, row[column], now[key][new_name], key, service_profiles)
                            if why:
                                notes[f'changed  {target}.{new_name}: {why}'] += 1
                            else:
                                problems.append(f'{target}.{new_name} changed in row {key[0]}')
                    continue
                filled = [(k, r[column]) for k, r in was.items() if r[column] not in (None, '')]
                if table == 'pages_sitesettings' and column in DIWALI:
                    notes[f'removed  {table}.{column}: old Diwali theme setting (kept in the backup)'] += len(filled)
                elif table == 'crm_imageasset' and column == 'internal_instructions':
                    for key, text in filled:
                        if not new.execute('SELECT 1 FROM crm_worknote WHERE task_id = ? AND body = ?', (key[0], text)).fetchone():
                            problems.append(f'instructions of task {key[0]} were not carried over to a note')
                    notes['moved    task instructions into coordinator notes'] += len(filled)
                elif filled:
                    problems.append(f'column {table}.{column} was removed and held {len(filled)} value(s)')
        for name in sorted(schema(old, 'trigger') - schema(new, 'trigger')):
            problems.append(f'database protection {name} is gone')
        health = new.execute('PRAGMA integrity_check').fetchone()[0]
        if health != 'ok':
            problems.append(f'integrity check: {health}')
        broken = {(TABLES.get(r[0], r[0]), r[1]) for r in old.execute('PRAGMA foreign_key_check')}
        for table, rowid in sorted({(r[0], r[1]) for r in new.execute('PRAGMA foreign_key_check')} - broken)[:10]:
            problems.append(f'{table}: row {rowid} points at something that does not exist')
        added = len(new_tables - old_tables - set(TABLES.values()))

    print(f'\nCompared {checked} existing rows. New empty or default-filled tables: {added}.')
    for note, count in sorted(notes.items()):
        print(f'  {note} ({count})')
    if problems:
        print('PROBLEMS:')
        print('\n'.join(f'  {p}' for p in problems[:50]))
        return False
    print('Every existing row is present, and nothing changed beyond the lines above.')
    return True


def migrate(path):
    sys.stdout.flush()
    return subprocess.run([sys.executable, str(Path(__file__).resolve()), '--worker', str(path)], cwd=ROOT).returncode == 0


def django_settings():
    sys.path.insert(0, str(ROOT))
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
    from django.conf import settings
    return settings


def worker(path):
    """Fix the website migration history if needed, then migrate the database at `path`."""
    django_settings().DATABASES['default']['NAME'] = path
    import django
    django.setup()
    from django.core.management import call_command
    from django.db import connection
    from django.db.migrations.recorder import MigrationRecorder

    if str(connection.settings_dict['NAME']) != path:
        sys.exit('Refusing to continue: Django is not using the expected database.')
    recorder = MigrationRecorder(connection)
    marker = ('pages', '0011_webinars')
    if marker not in recorder.applied_migrations():
        exec(compile((ROOT / 'scripts' / 'fix_site_migrations.py').read_text(encoding='utf-8'), 'fix_site_migrations', 'exec'), {})
        if marker not in recorder.applied_migrations():
            sys.exit(1)
    call_command('migrate', interactive=False)


def main():
    options = sys.argv[1:]
    if options[:1] == ['--worker']:
        return worker(options[1])
    if options not in ([], ['--apply']):
        sys.exit(__doc__)
    database = django_settings().DATABASES['default']
    live = Path(database['NAME'])
    if not database['ENGINE'].endswith('sqlite3') or not live.is_file():
        sys.exit('This script is for an existing SQLite database only.')

    folder = Path.home() / 'db-backups'
    folder.mkdir(mode=0o700, exist_ok=True)
    stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
    backup, trial = folder / f'before-{stamp}.sqlite3', folder / f'trial-{stamp}.sqlite3'
    copy(live, backup)
    copy(backup, trial)
    print(f'Backup saved: {backup}\n\n=== TRIAL on a copy (the real database is not touched)')
    try:
        passed = migrate(trial) and compare(backup, trial)
    finally:
        trial.unlink(missing_ok=True)
    if not passed:
        sys.exit('\nTRIAL FAILED. The real database was not changed.')
    if not options:
        print('\nTRIAL PASSED. The real database was not changed. To do it for real:\n  python scripts/safe_migrate.py --apply')
        return

    print('\n=== APPLYING to the real database')
    final = folder / f'before-apply-{stamp}.sqlite3'
    copy(live, final)
    if migrate(live) and compare(final, live):
        print(f'\nDONE. Existing data verified. Backup kept at {final}')
        return
    sys.exit(f'\nCHECK FAILED. Keep the app stopped and send this output. Backup: {final}\nTo put the backup back:\n'
             f'  python -c "import sqlite3; s=sqlite3.connect(\'{final}\'); d=sqlite3.connect(\'{live}\'); s.backup(d); d.close()"')


if __name__ == '__main__':
    main()
