"""One-time fix for a server that generated its own `pages` / `leadfinder` migrations.

Those apps' migrations used to be ignored by git, so the server's files have different names from
the repository's and `migrate` stops with NodeNotFoundError or InconsistentMigrationHistory.
This rewrites only the migration history (the django_migrations table) of those two apps so it
uses the repository's names. No table or row of your data is touched.

Back up the database, remove the server's own files from both migrations folders, `git pull`, then:

    python manage.py shell -c "$(cat scripts/fix_site_migrations.py)"
    python manage.py migrate

It checks first that the tables match what is about to be recorded, and changes nothing if not.
"""
from django.db import connection, transaction
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.recorder import MigrationRecorder

# How far the server's tables have already got, in the repository's migration names.
UPTO = {
    'pages': '0014_meta_tracking_settings',
    'leadfinder': '0003_business_ig_bio_business_ig_checked_at_and_more',
}

disk = MigrationLoader(None)
problems = [
    f'{app}: the server\'s old migration files are still in the folder: {", ".join(sorted(names))}'
    for app, names in disk.detect_conflicts().items() if app in UPTO
]
if not problems:
    with connection.cursor() as cursor:
        tables = connection.introspection.table_names(cursor)
        for app, last in UPTO.items():
            state = disk.project_state((app, last))
            for model in state.apps.get_app_config(app).get_models(include_auto_created=True):
                table = model._meta.db_table
                want = {f.column for f in model._meta.local_concrete_fields}
                have = set()
                if table in tables:
                    have = {c.name for c in connection.introspection.get_table_description(cursor, table)}
                if want != have:
                    problems.append(f'{table}: missing {sorted(want - have)}, extra {sorted(have - want)}')

if problems:
    print('STOPPED, nothing was changed:')
    print('\n'.join(problems))
else:
    recorder = MigrationRecorder(connection)
    with transaction.atomic():
        recorder.migration_qs.filter(app__in=UPTO).delete()
        for app, last in UPTO.items():
            for name in sorted(n for a, n in disk.disk_migrations if a == app and n[:4] <= last[:4]):
                recorder.record_applied(app, name)
                print('recorded', app, name)
    print('DONE. Now run: python manage.py migrate')
